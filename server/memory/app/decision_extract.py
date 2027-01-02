"""`loom decisions extract`: mine one knowledge document into decision records.

The model reads the document whole, or in windows of whole sections when it is longer
than `memory_decision_extract_window_chars`, once, and once more when its reply holds no
decision. It writes each decision as a maintainer would (outcome, reasons, rejected
options, in its own words), each claim citing quotes of the text; a claim none of whose
quotes is in the text is left out, and a decision whose outcome has none is dropped
(`server.memory.domain.decision_extract`). A second call over the same text, the support
check, keeps only the claims their quotes state or directly imply, and reads each of the
extractor's stored decisions on this document against the text: still stated, and which
candidate restates it. A kept candidate is reconciled against what the namespace already
holds, then written through `decision.record` under one fixed identity, so a re-run
revises the extractor's own rows instead of writing beside them:

- the key's active record is the extractor's and the support check finds it still stated,
  and its row carries the same files, source, constraint and repository tags: nothing is
  written but a tags-only write that clears a `source-changed` tag (a frozen row may
  also gain the repository's tag); with other row fields, an unfrozen one is
  recorded again in its stored words, unless its outcome is recorded: then only its tags
  are reconciled;
- it is found no longer stated and its row is the extractor's, not frozen, and from this
  document: recorded again (Revise), unless its outcome is recorded: then it
  is tagged `source-changed`;
- it is found no longer stated and its row is frozen (pinned, attested in its current
  form, edited by someone else since it was extracted, restored by a person after its
  document was removed, or of a content author that could not be read) and from this
  document: nothing is written, the new body is printed in the run's
  report, and the row is tagged `source-changed`, a tag a later run drops once the
  document says the same again;
- its row is another writer's or another document's: nothing is written;
- no record under the key, but a pinned or attested decision row reads the same at or
  above the conflict threshold: skipped as already recorded.

A stored row's verdict holds over every window: stated when any window states it, no
longer stated only when every window says so in two checks (the second without
candidates), else not judged. A candidate that restates a stored decision not found gone
is not written, under a new key or the key of a stored decision not found stated: the
stored row and its stage stand. After the writes, the extractor deletes its rows citing
this document, unless frozen, that are no longer stated. A row it keeps (frozen, or with
a recorded outcome) that is no longer stated is tagged `source-changed` instead. A row
not judged is never flagged or deleted; one that is not frozen or acted on is recorded
again when the run gives its key and that candidate restates no other row not found
gone: as the text reads when the words differ, in its stored words when only its row
fields do. A refused write is reported and the run goes on; a model call held for the
org (`customer.HOLDS`) stops the run before any write.

The extractor's rows on this document are those whose lineage edge names the document
and the row's memory id (`server.memory.app.decision_lineage`,
docs/architecture/decision-lineage.md): one read of the document's edges. Before it, a
row citing the document with no edge of its own (an older build mined it, or its edge
write failed) gets the lineage worker's edge, so the run reads it as its own; a dry run,
which writes no edge, stops there instead. Finding such rows costs, in each namespace
an earlier run may have written to, one read of the namespace's extractor rows (a prefix
of the sort key) anti-joined with their edges, even once every row has an edge. After the
writes, each row written, revised or found unchanged gets its edge with the
candidate's quotes; a failed edge write is reported apart from the refusals, and a
later run, or for a document the lineage worker, writes an edge it left missing. Each
quote is located in the document's text and, for a meeting or chat, in the turn map of
the mined revision
(`server.memory.domain.quote_turns`): the speaker, offsets and time come from the map,
never from the model, and a meeting or chat decision is recorded with `valid_at` = when
its outcome quote was said, else the item time; once versions are kept, so is any other
mined decision. Once every write and the retire step are done, each decision whose
lineage the run changed sends its lineage link set (`decision_lineage_links.assert_set`),
and a new decision that another scope's decision states too, or one of this document's
whose set was never sent and that the run leaves standing, is joined to it by `restates`
or `revises` (`decision_lineage_write.scope_match`); a comparison that could not be made
leaves the new decision unwritten, as a deferred placement does, and the other's set
unsent.

A merged pull request's description is the second kind of source
(`server.memory.app.pr_decision_extract.extract_pr`, `loom decisions extract-pr`). Each
loader builds an `ExtractSource`, `extract_document` from a document and `extract_pr` from
a PR, and `extract_source` runs either. The PR profile sends its windows fenced as data,
needs a quoted and supported reason, writes at most 5 undecided rows into the trunk
citing `pr:<repo>#<n>`, and repairs its own missing edges before its read
(`_backfill_pr`): the lineage worker reads `knowledge:` citations only. Any run writes
nothing for a candidate that states a decision a person deleted (`deleted_by_person`),
and a PR's run nothing for one its unedited Loom block lists (`already_in_block`) or a
run linked to it recorded (`already_recorded`).

A document outside a repository's code namespace names the repository: its code names
resolve in the repository's trunk, and the rows go there or stay beside the document,
tagged with the repository (`_target`). Every memory row the reconcile and retire steps
read is in the namespace the rows go to (`_read_own`). Runs in-process: with no auth
context (the CLI) the operator may do everything; with one bound, `_target` checks the
document's, the repository's and the target namespace, and `_read_own` the trunk of the
document's branch namespace.

Mining a document is a derivation leg (`server.workers.derivation_census.DERIVATION_LEGS`):
each decision it writes carries the label derived from the document into the rows'
namespace (`labels.derive_label`), so a decision mined from a document whose namespace
carries a removal carries the same removal. A document whose derived label names a
namespace is not mined, since a decision's record is kept only in the namespace itself.

A document of an access mirror (a per-item item) is mined into the mirror, once every live
server reads a decision there through its item's list (`decision_gates.per_item_ready`):
its scope is its list origin (`decision_scope.item_scope`), so its decisions are placed
only onto the extractor's decisions of that list origin, each new one keyed by it
(`decision_scope.item_key`) and recording the list origin and the item it came from, and
joined to no decision of the collection or of another list origin, not even by a link
(`decision_lineage_write.link_scopes`). Such a decision carries the mirror's label and no
item entry: who reads it is the item's list.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import secrets
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, tzinfo
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Protocol
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from server.auth import namespace_labels
from server.auth.authz import row_in_scope
from server.auth.context import current_auth
from server.code.app.prose_candidates import CodeDiscovery, discover_candidates
from server.code.domain.extract.lang_markdown import is_markdown_path
from server.code.domain.index.repos import derived_once
from server.core import audit_label, label_scope
from server.core.background import TaskSet, bounded_gather
from server.core.ch import decision_reads, own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.errors import LoomServerError, PreconditionFailedError
from server.core.listed_names import quoted_name, quoted_scope
from server.core.naming import is_mirror_name
from server.core.pg_lease import PublicationPending
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import discussion_reads
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.knowledge.domain.rolling import Recorded, Rolling, document_rolling, marked
from server.knowledge.domain.slack import MiningHold
from server.knowledge.domain.source_fields import ITEM_TYPE_KEY
from server.knowledge.domain.sources import KnowledgeSource
from server.llm import customer
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app import decision_current, decision_gates, decision_lineage, labels
from server.memory.app import decision_lineage_write as placing
from server.memory.app import decisions as svc
from server.memory.app.check_flag_inputs import entity_names, glossary_terms
from server.memory.app.decision_people_resolve import from_display_name, from_turn
from server.memory.app.decision_scope_keys import may_be_disambiguated, revised_keys
from server.memory.domain import decision_attribution as attribution
from server.memory.domain import decision_extract as dx
from server.memory.domain import decision_versions
from server.memory.domain.check_flags import check_flags, entity_candidates
from server.memory.domain.corpus_synthesis import CorpusChunk, Window, windows
from server.memory.domain.decision_people import People, PersonRef, names_person, read_people
from server.memory.domain.decision_provenance import DecisionProvenance
from server.memory.domain.decision_schema import (
    CONSTRAINT_TAG,
    PROPOSED_TAG,
    SCHEMA_NAME,
    SOURCE_CHANGED_TAG,
    WINDOW_TAG,
    window_tag,
    windowed,
)
from server.memory.domain.decision_scope import Scope, disambiguated, item_scope, scope_of
from server.memory.domain.decision_statement import alternatives, collapse_ws
from server.memory.domain.delete_marks import DELETE_VERSION_TRACE
from server.memory.domain.files import detect_value_files, normalize_files
from server.memory.domain.labels import LabelSet, RowLabel, labelled, row_label
from server.memory.domain.lineage import (
    DISCUSSION_ORIGINS,
    EXTRACTOR_AGENT,
    SUPPORTING_STATES,
    WINDOW_CAUSE,
    CheckFlag,
    LineageEdge,
    Quote,
    citation_prefix,
    cut_quote,
    deleted_by_principal,
    item_time_of,
    item_type_of,
    origin_of,
    quote_sha256,
)
from server.memory.domain.provenance import DeclaredSourceClass
from server.memory.domain.quote_turns import locate_quotes, said_time, speaker_person_keys
from server.memory.domain.record_kinds import state_writer
from server.memory.domain.review_state import standing_reject
from server.memory.domain.trust import confirmed, row_content_sha256, verification_state
from server.memory.store import (
    Identity,
    KindRecord,
    MemoryRow,
    actors_by_key,
    decision_proposals,
    decision_reviews,
    decision_sources,
    get_by_key,
    live_writer_record,
    memory_rows_by_identity_keys,
    records,
)
from server.observability import cost_accumulator, degradations
from server.observability.genai import llm_stage
from server.operations.base import Role
from server.settings.budgets import llm_max_tokens

if TYPE_CHECKING:
    from server.knowledge.api.models_knowledge import KnowledgeGetInput

log = logging.getLogger(__name__)

DESIGN_DOC_TAG = "source-kind:design_doc"
# A model's reading of a document, ranked below a row someone wrote directly.
EXTRACTED_CONFIDENCE = 0.5
# The edge states of a row the run reads as its own on this document: a deleted edge names
# no address and a refused one a decision a person marked wrong.
_OWN_EDGE_STATES = ("live", "kept", "retired")
# What lets a Slack copy `extract_document` refused be mined, by why its channel's notice
# holds it (`mining_notice.copy_mining_hold`).
_NOTICE_HELD: Final[dict[MiningHold, str]] = {
    "notice": "post the source's notice that names decision mining in the channel and "
    "confirm it first",
    "no_entry": "its source records no notice confirmed for the channel",
}


# What a candidate did to the namespace.
Action = Literal[
    "written",
    "revised",
    "unchanged",
    "flagged",
    "already_flagged",
    "row_changed",
    "not_ours",
    "outcome_known",
    # A pinned or attested row under another key reads as the candidate, or a team decision
    # a run linked to the PR recorded states it.
    "already_recorded",
    # A line of the PR's unedited Loom decisions block states the candidate.
    "already_in_block",
    # A person deleted the decision this source states again: it is not rewritten.
    "deleted_by_person",
    # A row a person marked wrong (status `rejected`): the extractor leaves it.
    "rejected",
    # The extractor's row whose current text a person's correction in review wrote: the
    # document's wording does not change it.
    "reviewer_corrected",
    # The candidate states one of the extractor's decisions again (a lineage edge on it),
    # or this document is a source of one of its versions and still states it.
    "restated",
    # A change to one of the extractor's decisions: its current version, a version said
    # before the current one (history), or a proposal waiting for a reviewer since a
    # person or a process stands behind the current one.
    "version",
    "history",
    "proposal",
    # Left for the next mining: the placement's model call was lost, the decision it
    # restates or changes moved since it was read or its lease was busy, a new decision's
    # comparison with the link scopes could not be made, a dry run placed nothing, or the
    # support check gave no verdict on what this document, one of the decision's
    # sources, stated.
    "deferred",
]


@dataclass
class RecordReport:
    memory_key: str
    # row_changed (the reconcile read or a tag write found its row gone or moved on) is
    # reported in `races`; the caller keeps it out of `records`.
    action: Action
    # The decision.record body, with the identity the write goes (or would go) under; for
    # a row the run writes, revises or leaves unchanged, in the words the row then holds,
    # which its edge's check flags are found in.
    body: dict[str, Any]
    # One line per mention looked up in the code index: name, signal, what it resolved to.
    signals: list[str] = field(default_factory=list)
    # Pull request numbers and setting names, for a human to resolve into files.
    unresolved: list[str] = field(default_factory=list)
    note: str = ""
    # The candidate's quotes of the source, outcome first, as a dry run prints them.
    quotes: tuple[str, ...] = ()
    # "deleted" or "rewritten": the row the reconcile read or a tag write found deleted or
    # rewritten since the run read it.
    race: str = ""
    # Why a placement left the candidate for a mining of the same revision (its target's
    # lease was busy, or the target or this document's edge on it moved since the read):
    # reported as a transient refusal too, so the mining worker mines the document again.
    retry: str = ""
    # The decision its placement found is being stated again after a privacy removal
    # (`placing.Placed.rederiving`): the run reports it as its re-derivation wait.
    rederiving: bool = False
    # The reason of the 503 the label of the decisions its placement found answered
    # (`placing.Placed.label_wait`), or that of the decisions of another scope it was
    # compared with (`placing.scope_match`): the run reports it as its label wait.
    label_wait: str = ""
    # Preview evidence only: semantic hits never enter body["files"] or stored links.
    code_discovery: CodeDiscovery | None = None


@dataclass
class Dropped:
    section: str
    reason: str
    quote: str = ""
    # A read the run needed (a window, or a read or write of the candidate) was refused or
    # failed (the reason says which): it counts toward the exit code, as
    # `ExtractReport.refused` does.
    refused: bool = False
    # The refusal is one every later run gets too (`PERMANENT_REFUSALS`): the
    # document, not the moment, decides it.
    permanent: bool = False


@dataclass
class Retried:
    """A second read of a window: the section it is reported under and why."""

    section: str
    reason: str


@dataclass
class ExtractReport:
    source_uri: str
    dry_run: bool
    # Why the run read nothing and retired nothing: a refusal of its target (`_target`), no
    # document, no chunks for the current embedding model, no usable model, the extractor's
    # rows unreadable, elsewhere or linked to another repository (`_read_own`), or no window
    # read.
    error: str = ""
    windows: int = 0
    records: list[RecordReport] = field(default_factory=list)
    dropped: list[Dropped] = field(default_factory=list)
    image_only: list[str] = field(default_factory=list)
    # A second read of a window, and why: its reply held no decision. A window gets at
    # most one extra read.
    retried: list[Retried] = field(default_factory=list)
    # Keys deleted (or, in a dry run, to delete): the extractor's rows the support check
    # found no longer stated, twice.
    retired: list[str] = field(default_factory=list)
    # "<old key> -> <key>" for each extractor row deleted (or to delete) because it is no
    # longer stated and this run recorded the decision under another key in its place.
    replaced: list[str] = field(default_factory=list)
    # Keys of decisions another document still states, of which this document no longer
    # states what it stated: only its lineage edge is dropped (and any version left with no
    # source retired), never the decision.
    retired_sources: list[str] = field(default_factory=list)
    # Keys tagged (or to tag) `source-changed`: frozen rows (`_frozen_reason`), and
    # rows with a recorded outcome, whose document now says otherwise.
    flagged: list[str] = field(default_factory=list)
    # Keys of rows the retire step keeps that gained (or would gain) the repository's tag;
    # a row reconcile tags says so in its record's note.
    linked: list[str] = field(default_factory=list)
    # The retire step's "<key>: refused: <code>" for a read or write the server refused,
    # "<key>: failed: <error>" for one a provider error stopped or a scope link not sent,
    # and the run's own "lineage links: failed: <error>" when it could not read which of
    # its decisions to compare with the link scopes. A candidate's is its `dropped` line,
    # marked `refused`.
    refused: list[str] = field(default_factory=list)
    # "<key>: deleted since the run read it" or "<key>: rewritten since the run read it":
    # a read or a write that found its row gone or moved on, a race the next run settles.
    races: list[str] = field(default_factory=list)
    # "<key>: <error>" for each row written, revised or found unchanged whose lineage
    # edge may not be written: the edge step failed, possibly after writing some of its
    # edges. The row stands, and a later run (or, for a document, the lineage worker)
    # writes a missing edge, so this is no refusal: the source is settled.
    edges_unwritten: list[str] = field(default_factory=list)
    # Keys whose stored lineage edge changed since the run read it (an erasure stamp, or
    # another writer's rewrite), so the run's rewrite did not land and the edge stays as
    # stored. Nothing rewrites a stamped edge, and the lineage worker never rewrites a
    # row's own edge: only another run on the source updates it. No refusal either.
    edges_moved: list[str] = field(default_factory=list)
    # The hold (`customer.HOLDS`) that stopped the run's model calls, its reads or its
    # writes: the org's calls are switched off or refused for now. A run held while
    # reading wrote nothing; one held while writing kept what it wrote. Neither retired.
    held: LoomServerError | None = None
    # The run's `read_deadline` passed before every window was read: it wrote and
    # retired nothing.
    out_of_time: bool = False
    # `may_write` said no before a write: the run stopped there; what it wrote stays.
    write_stopped: bool = False
    # The reason of the 503 the document's label answered (`_label`): `rollout_incomplete`
    # until every live build applies removals and keeps a decision's on its record,
    # `derivation_pending` while the label state cannot be read; `document_revised` when
    # the document was written again while the run read it (`_moved`); '' for none. That
    # run wrote nothing and called no model. Also the reason of a candidate's, the label
    # of the decisions its placement or its link scopes' search found
    # (`RecordReport.label_wait`): the run wrote its other candidates and left that one,
    # or that one's link, after its model calls (`windows`). A caller that retries waits
    # for it, as for a hold, rather than count a failed try.
    label_wait: str = ""
    # Whether the wait may be this document's alone: its own label carries an entry or a
    # removal, or a candidate waits. One that carries none waits with every document of
    # its namespace.
    label_wait_own: bool = False
    # A candidate was left because the decision its placement found is being stated again
    # after a privacy removal (`RecordReport.rederiving`), which may last until the
    # removal's deadline: the run wrote its other candidates, and a caller that retries
    # waits for it, counting no try, until a run places the candidate.
    rederive_wait: bool = False
    # What the placement's model calls spent (`_lineage_call`), part of the run's spend:
    # the mining worker books it to the source apart from the extraction's.
    lineage_usd: float = 0.0
    lineage_calls: int = 0
    # Keys of the decisions another link scope asked to compare again
    # (`ExtractSource.compare_again`) that the run left standing on the document without
    # comparing them: the model did not state one again, or the run flagged it, proposed
    # a change to it or left it to a person. The mining worker keeps them for the
    # document's next mining (`_asked_left`).
    asked_left: list[str] = field(default_factory=list)

    def reads_stopped(self) -> bool:
        return self.held is not None or self.out_of_time


def _confirmed(row: MemoryRow) -> bool:
    """A person or a process stands behind the row: pinned, or attested in its current
    form, read as memory.get reads it."""
    current = row_content_sha256(row)
    state = verification_state(row.verified_by, row.verified_sha256, current)
    return confirmed(row.pinned, state)


def _frozen_reason(row: MemoryRow, record: dict[str, Any], state: _Kept) -> str:
    """Why the extractor must not revise its own row on this document, or '': the frozen
    rule over the row, its record and its edge here (`decision_frozen_reason`), save that
    a row whose record holds an outcome reads '', since it is kept with its own report
    line and a re-record from the document would drop the outcome."""
    reason = decision_lineage.decision_frozen_reason(
        row,
        record,
        state.edges.get(row.memory_key),
        content_author=state.authors.get(row.memory_key),
    )
    return "" if reason == "outcome" else reason


def _frozen(row: MemoryRow, record: dict[str, Any], state: _Kept) -> bool:
    return _frozen_reason(row, record, state) != ""


def _on_this_document(row: MemoryRow, state: _Kept) -> bool:
    """The row is this document's: the run's lineage edge here names its memory id."""
    edge = state.edges.get(row.memory_key)
    return edge is not None and edge.memory_id == row.memory_id


def _is_extractor(agent: str, user_id: str, session_id: str) -> bool:
    return (agent, user_id, session_id) == (EXTRACTOR_AGENT, "-", "-")


def source_resource_id(namespace: str, source_uri: str, section: str) -> str:
    """The citation of a section, in the form context.pack gives a chunk."""
    return citation_prefix(namespace, source_uri) + section


def _unread_reply(stop_reason: str, cap: int, call: str) -> str:
    """Why a model reply could not be read as the JSON asked for; `cap` is the call's
    max_tokens and `call` its LLM_MAX_TOKENS entry."""
    if stop_reason in ("length", "max_tokens"):
        return (
            f"reply cut at the token limit ({cap}); lower --window-chars "
            "(LOOM_MEMORY_DECISION_EXTRACT_WINDOW_CHARS) or --max-per-section, or raise "
            f"{call} in LOOM_LLM_MAX_TOKENS_OVERRIDES"
        )
    reason = "the model's reply is not the JSON asked for"
    return f"{reason} (stop reason: {stop_reason})" if stop_reason else reason


def _fake_chosen() -> bool:
    """LOOM_LLM_PROVIDER names the fake model: the run reads with it on purpose."""
    from server.settings import settings

    return settings.llm_provider == "fake" and not settings.llm_provider_inferred()


def no_model_error() -> str:
    """Why the run must not start: it would read the document with the fake model, whose
    decisions pass grounding by construction and would be recorded as the
    document's. That is so when a keyed provider has no key (the client falls back to the
    fake) or when nothing chose a provider (it resolves to `fake`). A provider set to
    `fake` explicitly, with LOOM_LLM_PROVIDER, runs. Under LOOM_LLM_PROVIDER=none there
    is no model to read with."""
    from server.llm.client import provider_key_missing
    from server.settings import settings

    provider = settings.llm_provider
    if settings.llm_disabled():
        return (
            "LOOM_LLM_PROVIDER=none: no server-side LLM job runs, so decisions are not "
            "read from documents or pull requests"
        )
    if provider_key_missing(provider):
        return (
            f"LOOM_LLM_PROVIDER={provider} has no API key set, so the run would read the "
            "document with the fake model; set the key, or LOOM_LLM_PROVIDER=fake to run on "
            "it on purpose"
        )
    if provider == "fake" and not _fake_chosen():
        return (
            "no LLM provider is configured, so the run would read the document with the "
            "fake model; set LOOM_LLM_PROVIDER and its key, or LOOM_LLM_PROVIDER=fake to run "
            "on it on purpose"
        )
    return ""


# What a read or write the run makes may raise, reported per candidate or row (or as the
# run's error before any model call): a server refusal (an embedding provider that did not
# answer is PROVIDER_UNAVAILABLE), the provider's refusal of the request, or a timeout
# (memory.set and memory.search embed in-process and let these through as raised).
_REPORTED_ERRORS = (HTTPException, LoomServerError, httpx.HTTPError, TimeoutError)


# Refusals a write of the same candidate gets on every run: a blacklisted decision, a
# pinned peer it would contradict, a body the op will not take.
PERMANENT_REFUSALS = frozenset({"BLACKLISTED", "PINNED_CONFLICT", "VALIDATION_FAILED"})


def _code(e: BaseException) -> str:
    """The server's refusal code, or '' for a provider error or a timeout."""
    if isinstance(e, LoomServerError):
        return e.code
    if isinstance(e, HTTPException):
        detail: dict[str, Any] = e.detail if isinstance(e.detail, dict) else {}
        return str(detail.get("code") or e.status_code)
    return ""


def _refusal(e: BaseException) -> str:
    code = _code(e)
    return f"refused: {code}" if code else f"failed: {type(e).__name__}"


async def finish_writes(writes: TaskSet) -> None:
    """Wait for the units of one run (`writes`, as passed to `extract_document`) still
    running, such as the one a cancelled run left: a caller that bills the run's spend
    drains its accumulator after them. Another run's units are not waited for. A cancel
    of this wait leaves them running."""
    pending = [t for t in writes if not t.done()]
    if pending:
        await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))


async def _whole[T](writes: TaskSet, coro: Coroutine[Any, Any, T]) -> T:
    """Run one candidate's or one row's writes, with their audit rows, as one unit held in
    the run's `writes`, to the end even when the caller is cancelled: no row is left
    without its audit row. Every unit is registered for shutdown to drain
    (`server.core.background.drain_task_sets`)."""
    return await asyncio.shield(writes.spawn(coro, name="decision-extract-write"))


def _may_go_on(report: ExtractReport, may_write: Callable[[], bool] | None) -> bool:
    """Whether the next write may start; once `may_write` says no, the run stops
    writing (`write_stopped`): what it wrote stays, and nothing more is retired."""
    if may_write is None or may_write():
        return True
    report.write_stopped = True
    report.error = "stopped before every write: the run may no longer write"
    return False


@dataclass(frozen=True)
class Target:
    """Where a run reads and writes: the namespace holding the document, the one whose code
    index resolves its names, the one its rows go to, the repository's `repo:<id>` tag
    (empty with no repository, or one with no remote), the end of the window of a rolling
    copy the decision mining worker recorded (None for any other document), the window
    tag of each decision the run writes or tags (`_window_tags`), and for a per-item
    document, its list origin's scope in the collection's mirror (`item`)."""

    doc_namespace: str
    code_namespace: str
    rows_namespace: str
    repo_tag: str = ""
    window_end: datetime | None = None
    window_tags: Mapping[str, str] | None = None
    item: Scope | None = None

    @property
    def scope(self) -> Scope:
        """The scope the run's decisions are placed in: the per-item document's list
        origin, else the namespace its rows go to."""
        return self.item or scope_of(self.rows_namespace)

    @property
    def source_namespace(self) -> str:
        """The namespace that registers the document's source: the per-item document's
        collection, else the document's own namespace, wherever its rows go."""
        return self.item.namespace if self.item else self.doc_namespace

    def key_of(self, category: str, scenario: str) -> str:
        """The key a new decision of the run with `category` and `scenario` takes."""
        return self.scope.key(category, scenario)

    @property
    def row_tag(self) -> str:
        """The tag the rows carry: the repository's, unless they are in its own namespace."""
        return "" if self.rows_namespace == self.code_namespace else self.repo_tag

    def window_tag_of(self, key: str) -> str | None:
        """The window tag the row at `key` carries (`decision_schema.WINDOW_TAG`), '' for
        none; None when the run leaves the row's as it is."""
        return None if self.window_tags is None else self.window_tags.get(key)


@dataclass(frozen=True, slots=True)
class ExtractSource:
    """What one run reads, whatever its source: a knowledge document (`extract_document`)
    or a merged PR's description (`pr_decision_extract.extract_pr`)."""

    # "pr:<host>/<owner>/<name>#<n>", or the document's uri
    source_uri: str
    title: str
    windows: list[Window]
    profile: dx.Profile
    # The edge's origin, item type, item time and source name are read from it.
    metadata: dict[str, Any]
    # The source's kind tag first, then the repository's for a PR.
    tags: tuple[str, ...]
    # The document's user_id, `-` for a PR (the edge's `doc_user_id`); '' in a dry run
    owner: str
    # The document's revision, 0 for a PR
    revision: int
    # A PR's changed paths; () for a document
    files: tuple[str, ...]
    source_class: DeclaredSourceClass
    valid_at: datetime | None
    # What the PR's unedited Loom block states (`pr_block.block_claims`), and the
    # statements of the team decisions its linked runs recorded; () for a document.
    block_claims: tuple[str, ...]
    run_statements: tuple[str, ...]
    # The most decisions of the source its rows hold after the run (`_on_record`), a held
    # candidate (`_held`) taking no place; it replaces the per-section cap. 0 for no cap.
    max_candidates: int
    # What quotes are located in (`_located`); a PR's quotes are left unlocated.
    located: Located
    # The categories a conversation's decisions take: those of the namespace its rows go
    # to (`decision_categories.of`); () for any other source.
    categories: tuple[str, ...] = ()
    # An issue thread's one assignee, its decisions' owner lead (`_people_of`); None for
    # any other source.
    assignee: PersonRef | None = None
    # The label derived from the document (`placing.decision_label`): its removals; None
    # when it drops no namespace, and for a PR. A decision takes it joined with the
    # labels of the decisions its placement reads (`placing.CandidateReads`).
    label: LabelSet | None = None
    # The document's served row, which that label is derived from; None for a PR.
    head: labels.SourceRef | None = None
    # Keys of the document's decisions a mining of another link scope asked to compare
    # again (`placing.ask_compare`): each is compared with the link scopes as one that runs
    # no `decided_in` from the document yet, and asks nothing in turn.
    compare_again: frozenset[str] = frozenset()

    @property
    def removals(self) -> frozenset[str]:
        """The removals of `label`, which each decision mined from the source carries."""
        return placing.label_removals(self.label)

    def cite(self, doc_namespace: str, section: str) -> str:
        """A row's source_resource_id: the PR citation itself, or a document section's
        `knowledge:<ns>/<uri>#<section>`."""
        if self.profile == "pr_description":
            return self.source_uri
        return source_resource_id(doc_namespace, self.source_uri, section)

    def cited_section(self, doc_namespace: str, resource_id: str) -> str | None:
        """The section a row's citation names when it cites this source, else None."""
        if self.profile == "pr_description":
            return "" if resource_id == self.source_uri else None
        prefix = citation_prefix(doc_namespace, self.source_uri)
        return resource_id.removeprefix(prefix) if resource_id.startswith(prefix) else None


Into = Literal["repo", "source"]


async def _target(
    org: str, namespace: str, repo: str, into: Into | None, dry_run: bool
) -> Target | str:
    """The run's target, or why it may not run. With no `repo`, the document's namespace
    is all three. With one, its names resolve in the repository's trunk code
    namespace, and the rows go there (`into="repo"`) or stay beside the document tagged
    with the repository (`into="source"`, the default unless the document is in a code
    namespace). The caller must read the document and the repository and write where the
    rows go (read, for a dry run); with no auth context (the CLI) the operator may. A
    refusal names the repository as `written_ref` reads it, as a quoted name, and by no
    reference where that reading is empty."""
    from server.code.app.index.repo_registry import refresh_db_repos, registry_read
    from server.code.app.repo_scope import repo_trunk, trunk_namespace_of
    from server.code.domain.index.remote import written_ref
    from server.code.domain.index.repos import repo_for_namespace

    # A repository added from the dashboard is known once the snapshot is read; a run
    # without --repo needs it too, for the trunk of a branch namespace (`_read_own`).
    await refresh_db_repos()
    if not registry_read():
        # Without it a repository's trunk would read as none, and a check be skipped.
        return "could not read the repositories added from the dashboard; try again"
    # First, so nothing about the document's namespace reaches a caller who cannot read it.
    if not await _may(org, namespace, Role.VIEWER):
        return f"not allowed to read {org}/{namespace}"
    if is_mirror_name(namespace) and (refused := await _per_item_refusal(repo, into)):
        return refused
    if into not in (None, "repo", "source"):
        return f"--into is repo or source, not {into!r}"
    if not repo:
        if into:
            return "--into needs --repo"
        target = Target(namespace, namespace, namespace)
    else:
        trunk, tag = repo_trunk(org, repo)
        # The command names a repository as the ops do: a remote as its host/owner/name.
        named = written_ref(repo)
        # One answer for a repository that is not there and one the caller may not read.
        if not trunk or not await _may(org, trunk, Role.VIEWER):
            shown = quoted_name(named) if named else "of that name"
            return f"no repository {shown} you may read is configured in {org}"
        if into is None:
            into = "repo" if repo_for_namespace(org, namespace) else "source"
        home = trunk_namespace_of(org, namespace)
        if into == "source" and home and home != trunk:
            # Its rows would link to this repository's code and be read in another's.
            return "the document is in another repository's code namespace; use --into repo"
        target = Target(namespace, trunk, trunk if into == "repo" else namespace, tag)
        if not tag and target.rows_namespace != trunk:
            which = f"repository {quoted_name(named)}" if named else "the repository --repo names"
            return f"{which} has no remote to tag its rows with; use --into repo"
    # The document's namespace and the trunk were read-checked above; a dry run writes nothing.
    if not dry_run and not await _may(org, target.rows_namespace, Role.WRITER):
        return f"not allowed to write {org}/{target.rows_namespace}"
    return target


async def _may(org: str, namespace: str, role: Role) -> bool:
    """Whether the caller may act on `namespace` at `role`. A mirror opens to no token, so
    only a run with no caller (the mining worker, the operator's CLI) reads or writes
    one."""
    if is_mirror_name(namespace):
        return current_auth() is None
    try:
        # The refusal is the whole answer: an unverifiable grant counts as the server's.
        return await row_in_scope(org, namespace, role)
    except Exception as e:  # noqa: BLE001 — a gate that cannot check refuses
        log.warning("decisions extract: access check on %s failed (closed): %s", namespace, e)
        return False


async def extract_document(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    dry_run: bool,
    repo: str = "",
    into: Into | None = None,
    max_per_section: int = 3,
    window_chars: int | None = None,
    read_deadline: float | None = None,
    may_write: Callable[[], bool] | None = None,
    writes: TaskSet | None = None,
    notice_checked: bool = False,
    compare_again: Collection[str] = (),
    rolling_copy: Recorded | None = None,
    mined_for: tuple[KnowledgeSource, Rolling | None] | None = None,
) -> ExtractReport:
    """Mine `source_uri`, a document in `namespace`, into decision records; `repo` names
    the repository its code names resolve in and `into` where the rows go (`_target`).
    `dry_run` writes nothing and reports what a run would write. `read_deadline` (a
    `time.monotonic()` instant) bounds the model reads: a run still reading then stops
    with nothing written, so its writes and their audit rows are never cut short.
    `may_write` is asked before each candidate's or row's writes (the sync worker: its
    pass is not stopped and it holds the source's lease); each such unit runs whole, held
    in `writes` (a fresh set when none is given) for `finish_writes`. A copy of a rolling
    source is refused before any chunk read or model call, a dry run too, unless
    `rolling_copy` is the copy as the decision mining worker recorded it, so its decisions
    are purged with the copy's window: a copy written again since waits
    (`document_revised`), and each decision resting on it carries the end of its window,
    or an earlier one (`_window_tags`). So is a Slack copy whose channel's members were
    not told that a model reads it (`mining_notice.copy_mining_hold`), unless
    `notice_checked`: the mining worker left such copies out already. Whether a copy is a
    rolling source's is read (`document_reads.rolling_window`) unless the worker sends
    `mined_for`, the source it mines and the window its turn read, which judge the copy
    with no read. A document of an access mirror is mined into the mirror under its list
    origin's scope, once every live server runs the scope gate (`_per_item_refusal`,
    which refuses it before then and with `--repo` or `--into`), and only for a source
    that may mine (`copy_refusal`, which refuses a copy of a person's connected account
    before any chunk read, a dry run's too). One whose decisions cannot take the label
    derived from it (`_label`) is refused before any chunk read, and so is one stored apart
    in the namespace's derived shadow alone (`document_reads.stored_apart`), which the run,
    reading the namespace's own documents, finds no other way: its refusal names the
    address and nothing of the label. One written again while the run read it waits
    (`_moved`). `compare_again` names decisions of the document a mining of another link
    scope asked to compare again (`ExtractSource.compare_again`)."""
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app.document_reads import (
        document_chunks,
        ordinary_read,
        stored_apart,
    )
    from server.knowledge.app.mining_notice import copy_mining_hold, copy_refusal

    report = ExtractReport(source_uri, dry_run)
    if error := no_model_error():
        report.error = error
        return report
    # the document's namespace, the repository and each code name ask for their entry
    with derived_once():
        t = await _target(org, namespace, repo, into, dry_run)
        if isinstance(t, str):
            report.error = t
            return report
        address = KnowledgeGetInput(org=org, namespace=namespace, source_uri=source_uri)
        doc, head = await ordinary_read(address)
        if head is None or not doc.found:
            report.error = (
                _stored_apart_refusal(org, namespace, source_uri)
                if await stored_apart(address)
                else f"no live document {source_uri!r} in {org}/{namespace}"
            )
            return report
        meta = doc.metadata or {}
        if is_mirror_name(namespace):
            t = replace(t, item=await _item_scope(org, namespace, source_uri, head.access_json))
            if why := await copy_refusal(
                org, t.doc_namespace, t.source_namespace, source_uri, head.tags
            ):
                report.error = f"{source_uri!r}: {why}"
                return report
        if refused := await _rolling_refusal(
            org, t.source_namespace, source_uri, meta, head, rolling_copy, mined_for
        ):
            report.error, report.label_wait, report.label_wait_own = refused
            return report
        if rolling_copy is not None:
            t = replace(t, window_end=rolling_copy.ends)
        if not notice_checked and (
            hold := await copy_mining_hold(org, t.source_namespace, source_uri, meta)
        ):
            report.error = (
                f"{source_uri!r} is a copy of a Slack channel whose members were not told that "
                f"a model reads it, so it is not mined for decisions: {_NOTICE_HELD[hold]}"
            )
            return report
        label = await _label(org, t, head)
        if isinstance(label, _Unlabelled):
            report.error, report.label_wait, report.label_wait_own = label
            return report
        chunks = await document_chunks(org, namespace, source_uri)
        if moved := await _moved(address, head, chunks):
            report.error, report.label_wait, report.label_wait_own = moved
            return report
        if not chunks:
            report.error = (
                f"{source_uri!r} has no chunks for the current embedding model; run "
                f"`loom rechunk --org {org} --namespace {namespace} --source-uri {source_uri} "
                "--apply` first, or for a file uploaded through knowledge.ingest, which that "
                "command skips, ingest its original again"
            )
            return report
        from server.identity.app import decision_categories
        from server.settings import settings

        item_type = _item_type(meta)
        profile = dx.profile_for(item_type)
        categories: tuple[str, ...] = ()
        if profile == "discussion":
            try:
                categories = await decision_categories.of(org, t.scope.namespace)
            except _REPORTED_ERRORS as e:
                # Before any model call: a conversation's decisions take its categories.
                report.error = f"could not read the decision categories: {_refusal(e)}"
                return report
        image_only = dx.image_only_sections(doc.content or "")
        chars = window_chars or settings.memory_decision_extract_window_chars
        located = await _located(org, namespace, source_uri, doc)
        source = ExtractSource(
            source_uri=source_uri,
            title=doc.title or "",
            windows=source_windows(chunks, set(image_only), chars),
            profile=profile,
            metadata={**meta, "_tags": doc.tags or []},
            tags=(DESIGN_DOC_TAG,),
            # Only an edge write reads it, and a dry run writes none.
            owner="" if dry_run else await _document_owner(org, namespace, source_uri),
            revision=int(doc.revision or 0),
            files=(),
            source_class="derived",
            valid_at=None,
            block_claims=(),
            run_statements=(),
            max_candidates=0,
            located=located,
            categories=categories,
            assignee=_assignee(item_type, located),
            label=label,
            head=head,
            compare_again=frozenset(compare_again),
        )
        report = await extract_source(
            org,
            t,
            source,
            dry_run=dry_run,
            max_per_section=max_per_section,
            read_deadline=read_deadline,
            may_write=may_write,
            writes=writes,
        )
        report.image_only = image_only
        return report


async def _rolling_refusal(
    org: str,
    namespace: str,
    uri: str,
    meta: Mapping[str, Any],
    head: _ServedRow,
    copy: Recorded | None,
    mined_for: tuple[KnowledgeSource, Rolling | None] | None,
) -> _Unlabelled | None:
    """Why the copy at `uri` with `meta` is not mined now as a rolling copy, or None: one of
    a rolling source mined with no `copy` the decision mining worker recorded, and one
    derived again since the worker recorded it, which waits as the document's own
    (`_revised`), since no recorded range holds the revision its decisions would cite.
    The copy's window is judged from `mined_for`, the source the worker mines and its
    window, else read (`document_reads.rolling_window`)."""
    from server.knowledge.app.document_reads import rolling_window

    if copy is not None:
        return _revised() if head.revision != copy.revision else None
    window = (
        document_rolling(uri, meta, *mined_for)
        if mined_for is not None
        else await rolling_window(org, namespace, uri, meta)
    )
    if window is None:
        return None
    return _Unlabelled(
        f"{uri!r} is a copy of the rolling source {str(meta.get('source_name') or '')!r}: a "
        "rolling source's copies are mined only by the decision mining worker, which tracks "
        "each mined revision's window"
    )


# The error of an extraction of a document of an access mirror before every live server
# reads its decisions through the item's list.
_PER_ITEM_ROLLOUT_REFUSAL: Final = (
    "a document of an access mirror is mined only once every live server reads a decision "
    "there through its item's list; run it again once every server runs this version"
)


async def _per_item_refusal(repo: str, into: Into | None) -> str:
    """Why a document of an access mirror is not mined now: a repository or a destination
    named (`repo`, `into`), since a per-item decision goes only to the mirror and is filed
    under no repository's code names, or a live server that reads no decision in a mirror
    (`decision_gates.per_item_ready`); '' when it is mined."""
    if repo or into:
        return (
            "a document of an access mirror is mined into the mirror, never with --repo or --into"
        )
    if not await decision_gates.per_item_ready():
        return _PER_ITEM_ROLLOUT_REFUSAL
    return ""


async def _item_scope(org: str, mirror: str, source_uri: str, access_json: str) -> Scope:
    """The scope of the per-item document at `source_uri` in `mirror`, from the access list
    its served row stores (`access_json`): the list origin it names, else the document's
    own address, in the collection the mirror belongs to."""
    from server.knowledge.app.mirrors import home_of
    from server.knowledge.domain.access_list import from_json

    return item_scope(await home_of(org, mirror), mirror, from_json(access_json).origin, source_uri)


class _Unlabelled(NamedTuple):
    """Why a document's decisions are not mined (`ExtractReport.error`); the reason a
    caller waits out rather than count a failed try (`ExtractReport.label_wait`), and
    whether that wait is the document's own (`ExtractReport.label_wait_own`)."""

    error: str
    wait: str = ""
    own: bool = False


# The label wait for every live build to keep removals: it lasts until the fleet mark.
_FLEET_WAIT: Final = "rollout_incomplete"
# The note of a candidate left while its decision is being stated again.
_REDERIVING: Final = "its remaining sources are stating it again after a privacy removal"
# What a label that cannot be stored or read yet waits for, by the reason its 503 names,
# and what a document written again while the run read it waits for (`_moved`).
_LABEL_WAITS: Final[dict[str, str]] = {
    _FLEET_WAIT: (
        "a live build does not store this label or keep it on a decision's record; "
        "run it again once every build runs this version"
    ),
    "derivation_pending": "the label state could not be read; run it again shortly",
    "document_revised": "the document was written again while it was read; run it again",
}


class _ServedRow(labels.SourceRef, Protocol):
    """A document's served row, as `_moved` compares two reads of it."""

    @property
    def revision(self) -> int: ...


async def _moved(
    address: KnowledgeGetInput, head: _ServedRow, chunks: Sequence[CorpusChunk]
) -> _Unlabelled | None:
    """The wait of a document written again between the read of `head`, the row its
    decisions' label is derived from, and the read of its `chunks`: a chunk of a later
    revision, or a served row whose revision or label moved since. Mined under `head`'s
    label, the newer text would reach the readers a newer label leaves out. The wait is
    the document's own: the next run reads the new revision. None when nothing moved."""
    from server.knowledge.app.document_reads import ordinary_row

    newest = max((c.revision for c in chunks), default=0)
    now = await ordinary_row(address)
    if newest <= head.revision and now is not None and _served_as(now) == _served_as(head):
        return None
    return _revised()


def _revised() -> _Unlabelled:
    """The wait of a document written again since a revision of it was read: the
    document's own, so the next run reads the new revision."""
    reason = "document_revised"
    return _Unlabelled(
        f"could not label its decisions yet ({reason}): {_LABEL_WAITS[reason]}", reason, True
    )


def _served_as(row: _ServedRow) -> tuple[int, int, RowLabel]:
    """What of a document's served row its decisions' label and text are read from."""
    return row.revision, row.label_set_id, row_label(row)


async def _label(org: str, t: Target, head: labels.SourceRef) -> LabelSet | _Unlabelled | None:
    """What each decision mined from the document `head` is written with, before the
    decisions its placement reads join it: the label derived from it into the rows'
    namespace (`placing.decision_label`) when it drops a namespace, None when it drops
    none; else why nothing is mined. A label that names a namespace is refused, since a
    decision's record is kept only in the namespace itself, never in its derived shadow,
    and so is one that cannot be computed. One that cannot be stored or read yet (503),
    removals before every live build keeps them on a decision's record included, is a wait
    (`_label_wait`)."""
    try:
        label = await placing.decision_label(org, t.rows_namespace, (head,))
    except LoomServerError as e:
        if e.status_code == 503:
            return _label_wait(e, head)
        return _Unlabelled(f"could not label its decisions: {_refusal(e)}")
    if label is not None and label.stored_apart:
        return _Unlabelled(
            f"its decisions would be labelled {', '.join(label.names)}, and a decision "
            "is recorded only where every reader of its namespace may read it: not mined"
        )
    return label


def _stored_apart_refusal(org: str, namespace: str, uri: str) -> str:
    """The refusal of the document at `uri` stored in `namespace`'s derived shadow alone,
    under a label of its own that names a namespace or a person, or carries items: the
    decisions derived from it would carry that label, and a decision's record is kept only
    in the namespace itself (`_label`). It names the address asked for and nothing of the
    label, which no caller was served."""
    return (
        f"{uri!r} is stored apart from {quoted_scope(org, namespace)}, in its derived shadow, "
        "under a label that names another namespace or a person, or carries items: a "
        "decision is recorded only where every reader of its namespace may read it, so it is "
        "not mined"
    )


def _label_wait(e: LoomServerError, head: labels.SourceRef) -> _Unlabelled:
    """The wait of a document whose label cannot be stored or read yet (`e`), saying what
    it waits for. It is the document's own when the document carries a label of its own:
    one that carries none takes the label its namespace gives every document, so every
    document of the namespace waits with it."""
    reason = str(e.extra.get("reason") or _code(e))
    waits_for = _LABEL_WAITS.get(reason, _refusal(e))
    own = labelled(row_label(head))
    return _Unlabelled(f"could not label its decisions yet ({reason}): {waits_for}", reason, own)


async def extract_source(
    org: str,
    t: Target,
    source: ExtractSource,
    *,
    dry_run: bool,
    max_per_section: int,
    read_deadline: float | None,
    may_write: Callable[[], bool] | None,
    writes: TaskSet | None,
) -> ExtractReport:
    """Mine `source` into decision records at `t`, as `extract_document` describes. Its
    loader checked the model and the target and built the source; this reads the
    extractor's rows on it, the windows and the support checks, then writes, records the
    edges and retires. The run has no caller: each of its writes judges its peers as no
    principal (`label_scope.peers_judged_as`), beside only the rows every reader of the
    namespace reads, and reads its own rows, held to their hash, as it would outside."""
    with label_scope.peers_judged_as(namespace_labels.unattended_loader()):
        report = ExtractReport(source.source_uri, dry_run)
        report.windows = len(source.windows)
        # One scan of the extractor's rows on this source and their records, for the prompts
        # and the retire step; rows this run writes are skipped by the retire step.
        lineage = _Lineage()
        deleted: list[_Deleted] = []
        stated: dict[str, Mapping[str, str]] = {}
        try:
            own, report.error = await _read_own(org, t, source, lineage, dry_run=dry_run)
            if not report.error:
                deleted = await _deleted_by_person(org, t, source, lineage)
                stated = await _stated_texts(org, t, source, own, lineage.edges)
        except _REPORTED_ERRORS as e:
            # Before any model call: a run that cannot see its own rows reads nothing.
            report.error = f"could not read the extractor's rows: {_refusal(e)}"
        if report.error:
            return report
        known = _known_decisions(own)
        statements = {
            row.memory_key: dx.stored_statement(dict(stated.get(row.memory_key, record)))
            for row, record in own
        }
        state, answered = await _candidates(
            org, t, source, max_per_section, report, known, statements, deleted, read_deadline
        )
        state.edges, state.authors, state.stated = lineage.edges, lineage.authors, stated
        state.cited = {k for k, e in lineage.cited.items() if e.state != "deleted"}
        if not dry_run and source.profile != "pr_description":
            state.classify = functools.partial(_lineage_call, report)
        state.own_keys = {row.memory_key for row, _record in own if row.status != "rejected"}
        state.reviews = lineage.reviews
        if source.windows and not answered and not report.error:
            report.error = (
                "no window was read: every model call failed, came back unreadable, or "
                "answered nothing and failed when read again"
            )
        if report.error:
            # Held, out of time, its keys unread or nothing read: such a run must not write or
            # retire anything.
            return report
        try:
            t = replace(t, window_tags=await _window_tags(org, t, source, state, own))
        except _REPORTED_ERRORS as e:
            # Before any write: a decision would carry a window it does not have.
            report.error = f"could not read the windows its decisions rest on: {_refusal(e)}"
            return report
        state.located, state.rolling = source.located, t.window_end is not None
        if not dry_run:
            await _link_state(org, t, state, report, source.compare_again)
        # An empty TaskSet is falsy: the caller's is told apart from none by `is None`.
        units = TaskSet() if writes is None else writes
        written = await _write_kept(org, t, source, state, dry_run, report, may_write, units)
        if not dry_run:
            await _record_edges(org, t, source, state, report, may_write)
        if written is not None:
            await _retire(
                report, own, state, written, t.row_tag, may_write, units, label=source.label
            )
        if not dry_run:
            await _assert_links(org, t, state, report)
            report.asked_left = _asked_left(source, state, report)
        return report


async def _window_tags(
    org: str,
    t: Target,
    source: ExtractSource,
    state: _Kept,
    own: Sequence[tuple[MemoryRow, Any]],
) -> dict[str, str] | None:
    """Memory key -> the window tag of each decision of the run's candidates, which a run
    that writes it, or finds it still stated, moves its edge here to this revision for
    (`_window_of`). None, leaving each row's tag as it is, for a run of a document under no
    window none of whose rows carries a window tag."""
    if t.window_end is None and not any(windowed(row.tags) for row, _record in own):
        return None
    return await _window_of(org, t, source.source_uri, state.keys)


async def _window_of(org: str, t: Target, uri: str, keys: Collection[str]) -> dict[str, str]:
    """Memory key -> the window tag of the decision at each of `keys` once this document's
    edge on it cites this revision: the earliest end of the windows of the rolling copies
    it rests on (`window_tag`), this one's (`Target.window_end`) and those its edges on
    other documents cite at their revisions (`document_reads.copy_window_ends`), since the
    governance pass stamps each edge by its own copy's range and the cascade purges a
    decision at its first stamped edge; '' for one that rests on none."""
    from server.knowledge.app.document_reads import CitedCopy, copy_window_ends

    idents = sorted((t.rows_namespace, EXTRACTOR_AGENT, "-", "-", key) for key in keys)
    stored = await decision_sources.edges_of_decisions(org, idents)
    here = (t.doc_namespace, uri)
    others = [e for es in stored.values() for e in es if e.state != "deleted" and e.address != here]

    def cited(e: LineageEdge) -> CitedCopy:
        return (e.doc_namespace, e.source_name, e.source_uri, e.doc_revision, e.first_written_at)

    ends = await copy_window_ends(org, {cited(e) for e in others})
    found = {key: [t.window_end] if t.window_end else [] for key in keys}
    for e in others:
        end = ends.get(cited(e))
        if end is not None and e.key[4] in found:
            found[e.key[4]].append(end)
    return {key: window_tag(min(at)) if at else "" for key, at in found.items()}


async def _tag_placed(
    org: str, t: Target, source: ExtractSource, rec: RecordReport, *, label: LabelSet | None
) -> None:
    """Set the window tag (`_window_of`) of the decision a candidate of a recorded rolling
    copy was placed onto (`rec.memory_key`), on which this document's edge now cites this
    revision, the write carrying the candidate's `label` (`_set_tags`): the placement
    writes its version or edge as any caller, which keeps the row's reserved tag as stored.
    Under the decision's review lease, which a placement holds too: of two copies placed
    onto it at once, the later to take it reads both edges."""
    from server.memory.app.decision_review import review_lease

    if t.window_end is None:
        return
    key = rec.memory_key
    ident = decision_current.extractor_identity(org, t.rows_namespace)
    row = await get_by_key(ident, key, scope=WHOLE_NAMESPACE, fresh=True, strong=True)
    if row is None:
        return  # deleted since the placement: no row carries a tag
    async with review_lease(org, str(row.memory_id)):
        window = (await _window_of(org, t, source.source_uri, [key]))[key]
        await _reconcile_tags(rec, row, False, "", label=label, clears=False, window=window)


def _asked_left(source: ExtractSource, state: _Kept, report: ExtractReport) -> list[str]:
    """The keys of `source.compare_again` whose decision the run leaves on this document
    without comparing it with the link scopes (`state.compared`): one of its own rows
    that the retire step kept, the model having stated it no more, or one the run
    flagged, proposed a change to or left to a person. A decision gone from the document
    (`_retired_keys`) is not, nor is one a person marked wrong."""
    return sorted((source.compare_again & state.own_keys) - state.compared - _retired_keys(report))


async def _link_state(
    org: str, t: Target, state: _Kept, report: ExtractReport, compare_again: Collection[str]
) -> None:
    """What the run's lineage links start from, read once before its writes: whether they
    are written at all (`decision_lineage_links.ready`); then, together, the decisions
    this document states whose set was never sent, which run no `decided_in` from it yet,
    with those of `compare_again`, which another link scope asked to compare again
    (`decision_lineage_links.unlinked`), and, for a run that places its candidates, its
    link scopes (`placing.link_scopes`; None when unread). Decisions that cannot be read
    leave `state.unlinked` unread, and none is compared with the link scopes again. A run
    that has link scopes, or could not read them, then sends the set of none of this
    document's decisions it leaves standing (`_marks_held`, `_sends`), as that would clear
    the mark of one still to compare, and is refused, so a mining of the same revision
    compares them; a run with none has nothing to compare and still sends the set of each
    decision whose lineage it changed."""
    from server.memory.app import decision_lineage_links

    if not await decision_lineage_links.ready():
        return
    state.links = True

    async def unlinked() -> dict[str, datetime] | None:
        try:
            return await decision_lineage_links.unlinked(
                org, t.rows_namespace, state.edges, also=compare_again
            )
        except Exception as e:  # noqa: BLE001 — the run's writes must not wait on its links
            log.warning("decisions extract: unlinked decisions unread: %s", e)
            return None

    async def link_scopes() -> list[str] | None:
        if state.classify is None:
            return []
        return await placing.link_scopes(org, t.scope)

    state.unlinked, scopes = await asyncio.gather(unlinked(), link_scopes())
    state.link_scopes = None if scopes is None else tuple(scopes)
    if _marks_held(state):
        report.refused.append(f"lineage links: failed: {_UNLINKED_UNREAD}")


# The report actions after which a decision's lineage may hold another source, version
# or row state than its links do.
_LINKED_ACTIONS: Final = frozenset({"written", "revised", "restated", "version", "history"})
# The actions that leave the candidate's decision standing as its active version stands
# (`_AS_STORED`) or in the words the run writes (`_AS_WRITTEN`): a decision is compared
# with the link scopes, and its scope link sent, only after one of them. One the run
# flags, defers, proposes a change to or leaves to a person is not.
_AS_STORED: Final = frozenset({"unchanged", "outcome_known", "restated", "history"})
_AS_WRITTEN: Final = frozenset({"written", "revised", "version"})
_STANDING: Final = _AS_STORED | _AS_WRITTEN
_SCOPES_UNREAD: Final = "its link scopes could not be read"
_UNLINKED_UNREAD: Final = "the decisions with no link from this document could not be read"


def _marks_held(state: _Kept) -> bool:
    """Whether the run keeps the marks of this document's decisions it leaves standing:
    it could not read which are linked, and it has link scopes or could not read them,
    so a mining of the same revision compares them (`_link_state`, `_sends`)."""
    return state.unlinked is None and state.link_scopes != ()


def _unlinked(state: _Kept, memory_key: str) -> bool:
    """Whether no set of the decision `memory_key` holding this document's `decided_in`
    is sent yet: it had no edge here before the run, or its edge here runs no link yet.
    One the run could not read is not: its mark stays for a run that reads it."""
    if memory_key not in state.edges:
        return True
    return state.unlinked is not None and memory_key in state.unlinked


def _linked_keys(report: ExtractReport, state: _Kept) -> set[str]:
    """The keys of the target namespace whose lineage the run changed: the decisions it
    wrote, revised, restated or placed a version onto, or left unchanged or with its
    outcome known with no set holding this document's link sent yet (`_unlinked`: a
    decision mined before its links were kept gains them), and those whose row or source
    the retire step dropped (`_retired_keys`); less those whose comparison with the link
    scopes was deferred (`state.undecided`), whose sets keep the mark a mining of the same
    revision compares them by."""
    keys = {r.memory_key for r in report.records if _sends(state, r)}
    return (keys | _retired_keys(report)) - state.undecided


def _retired_keys(report: ExtractReport) -> set[str]:
    """The keys whose row or source on this document the retire step dropped: no longer
    stated, stated under another key now, or stated by another document alone."""
    keys = {*report.retired, *report.retired_sources}
    keys.update(line.split(" -> ", 1)[0] for line in report.replaced)
    return keys


def _sends(state: _Kept, r: RecordReport) -> bool:
    """Whether the run sends the set of the decision of `r`: its lineage changed
    (`_LINKED_ACTIONS`), or it stands as stored with no set holding this document's link
    sent yet (`_unlinked`). Never one of this document's decisions the run leaves
    standing while it keeps their marks (`_marks_held`): its set would clear the mark a
    later mining compares it by."""
    if _marks_held(state) and r.action in _STANDING and r.memory_key in state.edges:
        return False
    return r.action in _LINKED_ACTIONS or (
        r.action in _AS_STORED and _unlinked(state, r.memory_key)
    )


async def _assert_links(org: str, t: Target, state: _Kept, report: ExtractReport) -> None:
    """Once every write of the run is done, join each standing candidate to the decision
    of another scope it states (`state.scope_links`) by its link, sent with the whole set
    of the one that owns it (`decision_lineage_links.link_scope`), then send the set of
    each other decision whose lineage the run changed (`_linked_keys`,
    `decision_lineage_links.assert_set`), `decision_lineage_links.SENDS_AT_ONCE` at a time,
    each under its decision's review lease, which no write of the run still holds. A set
    is read from the stores under that lease and needs no hold on the document, so a run
    whose writes stopped still sends the sets of what it wrote. A scope link not sent is
    a refused write of the run (`report.refused`), and the candidate's own set is not sent
    either: the document is mined again, and that run finds the decision with no
    `decided_in` from it and compares it with the link scopes again. That mark holds
    until a set holding this document's `decided_in` is sent: another document's mining
    that restates the decision or places a version onto it, or a cascade act on it,
    before the document is mined again sends one, and the decision is not compared again.
    A candidate that waits for a label (`RecordReport.label_wait`) sends no set either;
    the worker counts no try for it until the row has waited out its passes. First of
    all, the run asks the mining of other link scopes to compare the decisions each
    standing candidate could not be shown (`state.asks`, `_asked`); a candidate whose
    asks were not sent sends neither its scope link nor its set, so the mining of the same
    revision asks again. Any other set not sent waits for its decision's next lineage
    event."""
    from server.memory.app import decision_lineage_links as lineage_links

    if not state.links:
        return
    standing = {r.memory_key for r in report.records if r.action in _STANDING}
    waiting = {r.memory_key for r in report.records if r.label_wait}
    asks = {
        k: rows
        for k, rows in sorted(state.asks.items())
        if k in standing and k not in waiting | state.undecided
    }
    unasked = await _asked(org, t, asks, report)
    joined = [
        (key, m)
        for key, m in sorted(state.scope_links.items())
        if key in standing and key not in unasked
    ]
    got = await bounded_gather(
        lineage_links.SENDS_AT_ONCE,
        (lineage_links.link_scope(org, m.owner_namespace, m.owner_key, m.link) for _, m in joined),
        return_exceptions=True,
    )
    unsent: set[str] = set()
    for (key, _match), sent in zip(joined, got, strict=True):
        if sent is not True:
            unsent.add(key)
            report.refused.append(f"{key}: failed: its scope link was not sent")
            log.warning("decisions extract: scope link of %s not sent: %s", key, sent)
    owned = {
        key for key, m in joined if (m.owner_namespace, m.owner_key) == (t.rows_namespace, key)
    }
    keys = sorted(_linked_keys(report, state) - owned - unsent - waiting - unasked)
    got = await bounded_gather(
        lineage_links.SENDS_AT_ONCE,
        (lineage_links.assert_set(org, t.rows_namespace, key) for key in keys),
        return_exceptions=True,
    )
    for key, sent in zip(keys, got, strict=True):
        if isinstance(sent, BaseException):
            log.warning("decisions extract: lineage links of %s not sent: %s", key, sent)


async def _asked(
    org: str, t: Target, asks: Mapping[str, Sequence[MemoryRow]], report: ExtractReport
) -> set[str]:
    """Send the run's asks to compare decisions of other link scopes with its own again
    (`placing.ask_compare`); answers the keys whose asks were not sent, so their sets are
    held back and a mining of the same revision compares them and asks again: a label
    that cannot be derived or kept yet (503) is the run's label wait, as a candidate's
    is, and any other failure a refused write of the run."""
    if not asks:
        return set()
    try:
        await placing.ask_compare(org, t.rows_namespace, asks)
    except Exception as e:  # noqa: BLE001 — an ask not sent holds its candidates back, retried with the document
        if isinstance(e, LoomServerError) and e.status_code == 503:
            _waits(report, str(e.extra.get("reason") or _code(e)))
        else:
            log.warning("decisions extract: asks to compare again not sent: %s", e)
            report.refused += [
                f"{key}: failed: its asks to compare again were not sent" for key in asks
            ]
        return set(asks)
    return set()


def _item_type(meta: Mapping[str, Any]) -> str:
    """The discussion item a document holds: the writer's stated item type when it is a
    discussion's (an issue or an email thread included), else `item_type_of`'s."""
    stated = meta.get(ITEM_TYPE_KEY)
    # Metadata is free-form: a list or a map there is no item type, and is not hashed.
    if isinstance(stated, str) and stated in dx.DISCUSSION_ITEM_TYPES:
        return stated
    return item_type_of(meta)


async def _located(org: str, namespace: str, source_uri: str, doc: Any) -> Located:
    """The mined document as the run reads it: its text, kind, item time and, for a
    discussion, the turn map of its revision. A map that cannot be read leaves the
    quotes without turns; mining goes on. A text served without hidden passages no longer
    holds the revision's character offsets, which an edge's quote ranges count in, so its
    quotes are stored unlocated: no range and no turn."""
    meta = doc.metadata or {}
    widened = await decision_gates.versions_ready()
    origin = origin_of(meta, widened=widened)
    if doc.hidden_omitted:
        return Located("", None, origin, item_time_of(meta), widened)
    revision = int(doc.revision or 0)
    turn_map = None
    if origin in DISCUSSION_ORIGINS:
        try:
            maps = await discussion_reads.turn_maps(org, namespace, [(source_uri, revision)])
            turn_map = maps.get((source_uri, revision))
        except Exception as e:  # noqa: BLE001 — a missing turn map degrades citations, never mining
            degradations.partial("decisions.extract", "turn_map_unread", e)
    return Located(doc.content or "", turn_map, origin, item_time_of(meta), widened)


async def _record_edges(
    org: str,
    t: Target,
    source: ExtractSource,
    state: _Kept,
    report: ExtractReport,
    may_write: Callable[[], bool] | None,
) -> None:
    """The lineage edge of each row the run wrote, revised or found unchanged, and of each
    decision this document is one of several sources of and still states
    (`state.restating`), where the edge read before the writes is missing or
    `edge_wanted` replaces it: one batch, asked of `may_write` only when there is an edge
    to write. A rewrite that found the stored edge moved since its read lists its key in
    `edges_moved`, and a failure lists every key of the batch in `edges_unwritten`, since
    it may come after part of the batch landed: the rows stand, and a later run (or, for
    a document, the lineage worker) writes a missing edge."""
    cands = {state.key_of(t, c.category, c.scenario): c for c, _section, _texts in state.kept}
    bodies = {
        r.memory_key: r.body
        for r in report.records
        if (
            r.action in ("written", "revised", "unchanged")
            or (r.action == "restated" and r.memory_key in state.restating)
        )
        and r.memory_key in cands
    }
    if not bodies:
        return
    try:
        mined = await _wanted_edges(org, t, source, state, cands, bodies)
        if mined and _may_go_on(report, may_write):
            missed = await decision_lineage.record_mined(
                org,
                [(row, replace(fresh, doc_user_id=source.owner)) for row, fresh in mined],
                form="lineage" if _lineage_columns(state) else "plain",
            )
            report.edges_moved += [e.key[4] for e in missed]
    except Exception as e:  # noqa: BLE001 — the decisions are written; a later run adds their edges
        log.warning("decisions extract: edges of %s not written: %s", source.source_uri, e)
        report.edges_unwritten += [f"{key}: {_refusal(e)}" for key in bodies]


async def _wanted_edges(
    org: str,
    t: Target,
    source: ExtractSource,
    state: _Kept,
    cands: dict[str, dx.Candidate],
    bodies: Mapping[str, dict[str, Any]],
) -> list[tuple[MemoryRow, LineageEdge]]:
    """Each row of `bodies` (key -> the decision.record body it was reconciled with, in
    the words the row holds) citing this source, paired with the edge just mined for it,
    a meeting decision's with its check flags, where `edge_wanted` says the edge read
    before the writes is to be written. A decision this document is one of several
    sources of cites the document of its current version: its edge takes the section the
    candidate was read from, and its quotes name the version the stored edge supports. A
    run whose flag inputs were not all read (`_MeetingFlags.whole`) leaves a stored edge
    that differs in its flags alone as it is: its flags were found with every input."""
    idents = [(org, t.rows_namespace, EXTRACTOR_AGENT, "-", "-", k) for k in bodies]
    rows = await memory_rows_by_identity_keys(idents, sequential=True)
    cited: list[tuple[MemoryRow, str, tuple[Quote, ...]]] = []
    for ident in idents:
        row = rows.get(ident)
        if row is None:
            continue
        key = row.memory_key
        restating = key in state.restating
        cites = bodies[key].get("source_resource_id") if restating else row.source_resource_id
        section = source.cited_section(t.doc_namespace, str(cites or ""))
        if section is None:
            continue
        quotes = state.quotes.get(key) or _quotes(cands[key], state.located)
        stored = state.edges.get(key)
        if restating and stored is not None and len(stored.record_ids) == 1:
            # As a placement tags them: an unchanged source then reads as unchanged.
            quotes = tuple(replace(q, record_id=stored.record_ids[0]) for q in quotes)
        cited.append((row, section, quotes))
    flags = await _meeting_flags(
        org, t, state.located, {row.memory_key: (bodies[row.memory_key], q) for row, _s, q in cited}
    )
    loc = state.located
    lineage_columns = _lineage_columns(state)
    mined: list[tuple[MemoryRow, LineageEdge]] = []
    for row, section, quotes in cited:
        stored = state.edges.get(row.memory_key)
        if stored is not None and stored.stance == "folded":
            continue  # a folded source keeps no quote
        fresh = decision_lineage.fresh_edge(
            org,
            row,
            doc_namespace=t.doc_namespace,
            source_uri=source.source_uri,
            section=section,
            doc_revision=source.revision,
            doc_metadata=source.metadata,
            quotes=quotes,
            check_flags=flags.by_key.get(row.memory_key, ()),
            widened=lineage_columns,
        )
        if lineage_columns:
            fresh = replace(
                fresh,
                said_at=said_time(quotes, loc.item_time if loc else None),
                speaker=quotes[0].speaker if quotes else "",
                speaker_keys=speaker_person_keys(quotes, loc.turn_map if loc else None),
                scope=t.scope.value,
                stance="states",
            )
        if flags.whole or stored is None:
            judged = fresh
        else:
            judged = replace(fresh, check_flags=stored.check_flags)
        # The edge at this document alone: `record_mined` judges a retired one again over
        # the row's own edges, which may mark a person's restore.
        if decision_lineage.edge_wanted(stored, row, judged, restored=False):
            mined.append((row, fresh))
    return mined


def _lineage_columns(state: _Kept) -> bool:
    """Whether the run's edges carry their lineage columns (said time, speaker), which a
    rewrite then writes too: once every live server keeps one record per mined decision,
    since an older one reads an edge as its row's only source. Before then a rewrite
    keeps the stored ones, as an older build's does."""
    return state.located is not None and state.located.widened


@dataclass(frozen=True)
class _MeetingFlags:
    """The check flags of a run's meeting decisions."""

    by_key: Mapping[str, tuple[CheckFlag, ...]]  # key -> its decision's flags
    # The glossary and the entity graph were both read: flags found without one are fewer
    # than an edge found with it holds.
    whole: bool = True


async def _meeting_flags(
    org: str,
    t: Target,
    loc: Located | None,
    said: Mapping[str, tuple[dict[str, Any], tuple[Quote, ...]]],
) -> _MeetingFlags:
    """The check flags of each decision of a meeting transcript (`said`: key -> its
    decision.record body and located quotes), matched against the speakers and
    participants of the turn map, the target namespace's glossary and the names its
    entity graph types: one glossary read and one entity read for the run. A read that
    fails flags without its words and is named in `degraded`; another origin carries no
    flags (chat is typed, a document was not heard)."""
    if loc is None or loc.origin != "meeting" or not said:
        return _MeetingFlags({})
    texts = {key: (_flag_fields(body), quotes) for key, (body, quotes) in said.items()}
    candidates = sorted(
        {c for fields, quotes in texts.values() for c in entity_candidates(fields, quotes)}
    )
    terms, entities = await asyncio.gather(
        _flag_words(glossary_terms(org, t.rows_namespace), "glossary_unread"),
        _flag_words(entity_names(org, t.rows_namespace, candidates), "entity_names_unread"),
    )
    tmap = loc.turn_map
    speakers = (
        [turn.speaker for turn in tmap.turns] + [p.name for p in tmap.participants] if tmap else []
    )
    # Off the loop: a full glossary over a long transcript's decisions is a few hundred
    # milliseconds of matching.
    by_key = await asyncio.to_thread(
        _flags_of,
        texts,
        speakers=speakers,
        entities=entities or (),
        terms=terms or (),
    )
    return _MeetingFlags(by_key, whole=terms is not None and entities is not None)


def _flags_of(
    texts: Mapping[str, tuple[dict[str, str], tuple[Quote, ...]]],
    *,
    speakers: Sequence[str],
    entities: Sequence[str],
    terms: Sequence[str],
) -> dict[str, tuple[CheckFlag, ...]]:
    """key -> the check flags of its decision's fields and quotes (`texts`)."""
    return {
        key: tuple(check_flags(fields, quotes, speakers=speakers, entities=entities, terms=terms))
        for key, (fields, quotes) in texts.items()
    }


def _flag_fields(body: dict[str, Any]) -> dict[str, str]:
    """The decision fields a check flag is found in, as decision.record stores them from
    the record body, so a flag's characters index the stored text."""
    return {
        "outcome": str(body.get("outcome") or "").strip(),
        "reasoning": str(body.get("reasoning") or "").strip(),
        "scenario": str(body.get("scenario") or "").strip(),
        "alternatives": "\n".join(svc.clean_alternatives(alternatives(body))),
    }


async def _flag_words(
    read: Coroutine[Any, Any, tuple[str, ...]], note: str
) -> tuple[str, ...] | None:
    """The words one read gives check flags; None, named in `degraded`, when it fails."""
    try:
        return await read
    except Exception as e:  # noqa: BLE001 — a flag input degrades flags, never mining
        degradations.partial("decisions.extract", note, e)
        return None


async def _document_owner(org: str, namespace: str, source_uri: str) -> str:
    """The user_id of the document's head (`-` a shared document), '' when it has none."""
    from server.knowledge.app.document_state import head_facts

    head = (await head_facts(org, namespace, [source_uri])).get(source_uri)
    return head.user_id if head is not None else ""


async def _write_kept(
    org: str,
    t: Target,
    source: ExtractSource,
    state: _Kept,
    dry_run: bool,
    report: ExtractReport,
    may_write: Callable[[], bool] | None,
    writes: TaskSet,
) -> set[str] | None:
    """Reconcile and write each kept candidate; the keys handled, for the retire step, or
    None when a hold on an embedding or `may_write` stopped the writes: the run then
    retires nothing, and a later run goes on from what it wrote. A candidate that restates
    a stored decision not found gone is not written, under a new key or the key of a
    stored decision not found stated; nor is one that states a decision a person deleted,
    a line of the PR's unedited block or a team decision a run linked to the PR recorded
    (`_held`), nor one past the source's `max_candidates` whose key is not an own row
    still stated (`_on_record`), the own rows' candidates going first (`_cap_order`)."""
    written: set[str] = set()
    discoveries = 0
    on_record = _on_record(source, state)
    # One under the key of a row the text states is reconciled as that row's candidate.
    kept_by = {
        heir: key
        for key, heir in state.heirs.items()
        if state.still.get(key) is not False and state.still.get(heir) is not True
    }
    for cand, section, texts in _cap_order(t, source, state):
        if not _may_go_on(report, may_write):
            return None
        key = state.key_of(t, cand.category, cand.scenario)
        if key in kept_by:
            report.dropped.append(
                Dropped(section, f"restates {kept_by[key]}, not found gone", cand.quote)
            )
            continue
        if held := _held(org, t, source, cand, section, key, state):
            # It writes nothing: the retire step still judges an own row under its key.
            report.records.append(held)
            continue
        if dropped := _refused_by_review(cand, section, state.reviews):
            # Handled this run: the retire step must not judge the key either.
            report.dropped.append(dropped)
            written.add(key)
            continue
        cap = source.max_candidates
        if cap and key not in on_record and len(on_record) >= cap:
            reason = f"the pull request already has {cap} decisions"
            report.dropped.append(Dropped(section, reason, cand.quote))
            continue
        try:
            rec = await _whole(
                writes,
                _reconcile(
                    org,
                    t,
                    source,
                    cand,
                    section,
                    texts,
                    dry_run,
                    still=state.still.get(key),
                    state=state,
                ),
            )
        except customer.HOLDS as e:
            report.held = e
            report.error = _held_error(org, e)
            return None
        except _REPORTED_ERRORS as e:
            # A blacklisted or newly pinned decision, a busy key, a store that timed out:
            # the other candidates and the retire step still run, and a re-run does not
            # stop at the same place.
            reason = f"{key}: {_refusal(e)}"
            permanent = _code(e) in PERMANENT_REFUSALS
            report.dropped.append(
                Dropped(section, reason, cand.quote, refused=True, permanent=permanent)
            )
            # Handled this run: the retire step must not judge the key it just failed on.
            written.add(key)
            continue
        _handled(rec, state, written)
        if rec.race:
            report.races.append(f"{rec.memory_key}: {rec.race} since the run read it")
        if rec.action == "row_changed":
            continue
        _note_left(report, rec, section, cand.quote)
        if rec.action in _HOLDS_A_ROW:
            on_record.add(rec.memory_key)
        if dry_run and not rec.body.get("files"):
            rec.code_discovery = await _discover_code(org, t, cand, texts, discoveries)
            discoveries += 1
        report.records.append(rec)
        if rec.action == "flagged":
            report.flagged.append(rec.memory_key)
    return written


def _note_left(report: ExtractReport, rec: RecordReport, section: str, quote: str) -> None:
    """Note on the run's report what the candidate of `rec` left for a later run, which
    the mining worker mines the document again for: a label it waits for, a transient
    refusal, or a decision its remaining sources are stating again."""
    if rec.label_wait:
        _waits(report, rec.label_wait)
    if rec.retry:
        # A transient refusal: the mining worker mines the document again for it.
        reason = f"{rec.memory_key}: deferred: {rec.retry}"
        report.dropped.append(Dropped(section, reason, quote, refused=True))
    if rec.rederiving:
        # A wait, never a failed try: the mining worker mines the document again until the
        # re-derivation ended and a run places the candidate.
        report.rederive_wait = True


def _waits(report: ExtractReport, reason: str) -> None:
    """Note on the run's report that a candidate waits for a label (`reason`): a wait, as
    for the document's own label, which the mining worker counts no try for until it has
    waited out its passes. A wait for the fleet mark stays the run's whatever a later
    candidate waits for: the worker mines such a row again only once the mark holds, with
    no model call before."""
    if report.label_wait != _FLEET_WAIT:
        report.label_wait = reason
    report.label_wait_own = True


def _handled(rec: RecordReport, state: _Kept, written: set[str]) -> None:
    """Note a reconciled candidate's key: cited, so no later candidate is placed onto it;
    handled, so the retire step leaves it, unless this run placed this document's new
    statement of it as a change (`state.placed_onto`); recorded when the run wrote its
    row."""
    state.cited.add(rec.memory_key)
    if rec.memory_key not in state.placed_onto:
        written.add(rec.memory_key)
    if rec.action in ("written", "revised"):
        state.recorded.add(rec.memory_key)


# A reconciled candidate's action that leaves a row of this source holding its decision.
_HOLDS_A_ROW: Final[frozenset[Action]] = frozenset(
    {
        "written",
        "revised",
        "unchanged",
        "flagged",
        "already_flagged",
        "outcome_known",
        "reviewer_corrected",
    }
)


def _cap_order(
    t: Target, source: ExtractSource, state: _Kept
) -> list[tuple[dx.Candidate, str, list[str]]]:
    """The kept candidates in the order `_write_kept` reconciles them: under a cap the
    own rows' first, in the reply's order, so a revision of a row the text edited keeps
    its place before a new decision takes it, under the row's key or, when the text
    words its scenario otherwise, as the heir of a row no longer stated."""
    if not source.max_candidates:
        return state.kept
    first = state.own_keys | {
        heir
        for key, heir in state.heirs.items()
        if key in state.own_keys and state.still.get(key) is False
    }
    return sorted(
        state.kept, key=lambda k: state.key_of(t, k[0].category, k[0].scenario) not in first
    )


def _on_record(source: ExtractSource, state: _Kept) -> set[str]:
    """The keys of the rows of this source that `max_candidates` counts before the first
    write: its own rows still stated or not judged, which stay whether or not a candidate
    names them (the retire step keeps them), so a new decision never takes a stated row's
    place. A row found no longer stated takes none: the retire step deletes it, or tags
    it `source-changed`. Empty with no cap."""
    if not source.max_candidates:
        return set()
    return {k for k in state.own_keys if state.still.get(k) is not False}


def _held(
    org: str,
    t: Target,
    source: ExtractSource,
    cand: dx.Candidate,
    section: str,
    key: str,
    state: _Kept,
) -> RecordReport | None:
    """The report of a candidate that writes nothing because the support check (or its
    key) matched it to a decision a person deleted, a line of the PR's unedited block or
    a team decision a run linked to the PR recorded; else None. A person's delete comes
    first: it is a Contract the writer asked for, and the other two only skip a copy."""
    held: tuple[tuple[Action, set[str], str], ...] = (
        ("deleted_by_person", state.deleted, "a person deleted it; the source states it again"),
        ("already_in_block", state.in_block, "the PR's decisions block lists it"),
        ("already_recorded", state.in_runs, "a run linked to the PR recorded it"),
    )
    hit = next(((action, note) for action, keys, note in held if key in keys), None)
    if hit is None:
        return None
    body = record_body(_record_input(org, t, source, cand, section, []))
    return RecordReport(key, hit[0], body, note=hit[1], quotes=tuple(cand.quotes()))


def _refused_by_review(cand: dx.Candidate, section: str, guards: _ReviewGuards) -> Dropped | None:
    """Why a candidate is not mined: an outcome quote of a decision a person marked wrong
    on this document (for good), or of one whose review records were not read (until a
    run reads them). The hash is of the quote as an edge stores it, cut."""
    hashes = {quote_sha256(cut_quote(q)) for q in cand.evidence if q.strip()}
    if hashes & guards.refused_quotes:
        reason = "a person marked this decision wrong; its quote is not mined again"
        return Dropped(section, reason, cand.quote, permanent=True)
    if hashes & guards.unread_quotes:
        reason = "its review records could not be read; mined again next run"
        return Dropped(section, reason, cand.quote, permanent=False)
    return None


async def _discover_code(
    org: str, target: Target, cand: dx.Candidate, texts: list[str], attempted: int
) -> CodeDiscovery:
    quote = "\n".join(
        dict.fromkeys(span for q in cand.quotes() if (span := dx.document_span(q, texts)))
    )
    if attempted >= 8 or not quote:
        note = "preview code discovery limit reached" if quote else "no grounded document quotation"
        return CodeDiscovery("deferred", target.code_namespace, note=note)
    return await discover_candidates(org, target.code_namespace, quote)


def _held_error(org: str, e: LoomServerError) -> str:
    return f"model calls for {quoted_name(org)} are held ({e.code}); try again later"


def source_windows(chunks: list[CorpusChunk], skipped: set[str], window_chars: int) -> list[Window]:
    """The windows sent to the model: one when the sent text fits `window_chars`, else
    windows of whole sections. A section judged image-only (`skipped`) is not sent.
    An empty-path chunk of an image-only preamble is skipped only when its own text is
    image-only too."""

    def sent(c: CorpusChunk) -> bool:
        if dx.no_words(c.text):
            return False
        if dx.breadcrumb(c.section_path) not in skipped:
            return True
        return not c.section_path and not dx.image_only(c.text)

    kept = [c for c in chunks if sent(c)]
    # A document that fits is read whole: `windows` closes a window at a section change
    # once it is a third full.
    if kept and sum(len(c.text) for c in kept) <= window_chars:
        return [Window(kept)]
    return windows(kept, window_chars=window_chars)


@dataclass
class _Lineage:
    """The run's own rows on this document as their lineage edges name them: key -> the
    edge here paired with its row, and key -> the author of the row's current content
    (`decision_sources.content_authors`; a key it lacks has an unknown author); and key
    -> every edge of the extractor's at this address, in any state, from the same read."""

    edges: dict[str, LineageEdge] = field(default_factory=dict)
    authors: dict[str, str] = field(default_factory=dict)
    reviews: _ReviewGuards = field(default_factory=lambda: _ReviewGuards())
    cited: dict[str, LineageEdge] = field(default_factory=dict)


@dataclass
class _ReviewGuards:
    """What people's reviews of the document's decisions forbid the run, read once from
    the review records of every edge of the extractor's on the document, in any state."""

    # Outcome-quote hashes (of the cut quote) of decisions a person marked wrong: a
    # refused edge's, and any edge's whose decision has a standing reject. A candidate
    # quoting one is not mined again from this document.
    refused_quotes: set[str] = field(default_factory=set)
    # Outcome-quote hashes of edges whose decision's records were not read: a candidate
    # quoting one waits for a run that reads them.
    unread_quotes: set[str] = field(default_factory=set)
    # memory_ids whose records were not read: a frozen row of them is left as it is.
    unread: set[str] = field(default_factory=set)
    # memory_ids of the extractor's rows whose current text a person's correction wrote.
    corrected: set[str] = field(default_factory=set)


async def _review_guards(
    org: str, namespace: str, edges: list[LineageEdge], rows: list[MemoryRow]
) -> _ReviewGuards:
    """The review guards of the document's edges (`edges`, every state) and the run's own
    rows on it (`rows`): one read of their records, none without an edge. A failed read
    leaves every decision of the document unread, named in `degraded`."""
    guards = _ReviewGuards(
        refused_quotes={
            e.outcome_quote_sha256 for e in edges if e.state == "refused" and e.outcome_quote_sha256
        }
    )
    ids = sorted({e.memory_id for e in edges})
    if not ids:
        return guards
    try:
        with own_write_reads():
            read = await decision_reviews.records_of(org, [(namespace, mid) for mid in ids])
    except Exception as e:  # noqa: BLE001 — unread reviews leave the reviewed rows as they are
        degradations.partial("decisions.extract", "reviews_unread", e)
        guards.unread.update(ids)
        guards.unread_quotes.update(x.outcome_quote_sha256 for x in edges if x.outcome_quote_sha256)
        return guards
    for edge in edges:
        if read.unread(edge.memory_id):
            guards.unread.add(edge.memory_id)
            if edge.outcome_quote_sha256:
                guards.unread_quotes.add(edge.outcome_quote_sha256)
        elif edge.outcome_quote_sha256 and standing_reject(read.get(edge.memory_id)) is not None:
            guards.refused_quotes.add(edge.outcome_quote_sha256)
    for row in rows:
        mid = str(row.memory_id)
        if mid in guards.unread:
            continue
        sha = row_content_sha256(row)
        if any(r.action == "correct" and r.sha256_after == sha for r in read.get(mid)):
            guards.corrected.add(mid)
    return guards


async def _edge_rows(
    org: str,
    namespace: str,
    doc_namespace: str,
    source_uri: str,
    states: tuple[str, ...],
    *,
    seen: list[LineageEdge] | None = None,
) -> list[tuple[MemoryRow, LineageEdge]]:
    """The extractor's live rows in `namespace` whose edge in one of `states` cites this
    document, each with that edge: an edge pairs with its key's row only when it names
    the row's memory id, since an earlier incarnation's edge names a row that no longer
    cites the document. The edges are read with sequential consistency: on a replicated
    ClickHouse a plain read can miss the edges `_backfill` just wrote, and the rows they
    name would read as another writer's. `seen` gains every edge read, in any state."""
    with own_write_reads():
        edges = await decision_sources.edges_of_documents(
            org, doc_namespace, [source_uri], namespace=namespace
        )
    if seen is not None:
        seen.extend(edges)
    edges = [e for e in edges if e.state in states]
    if not edges:
        return []
    rows = await memory_rows_by_identity_keys([(org, *e.key) for e in edges], sequential=True)
    return [
        (row, e)
        for e in edges
        if (row := rows.get((org, *e.key))) is not None and row.memory_id == e.memory_id
    ]


async def _read_own(
    org: str, t: Target, source: ExtractSource, lineage: _Lineage, *, dry_run: bool
) -> tuple[list[tuple[MemoryRow, dict[str, Any]]], str]:
    """The extractor's rows on this source where the run writes, with their records
    (`_own_records`), found by their lineage edges, which fill `lineage`; and why the run
    must not go on, or '': its rows for the source have no edge yet in a dry run
    (`_backfill`, `_backfill_pr`), are in the other namespace a run may write them to
    (`_rows_elsewhere`), or carry another repository's tag (any, for a run without
    `--repo` or a repository with no remote), which the run would drop or add to.
    Reconcile and retire read one namespace, so going on would leave the document's
    decisions in two places, or linked to the wrong repository."""
    from server.code.app.repo_scope import trunk_namespace_of

    source_uri = source.source_uri
    if source.profile == "pr_description":
        error = await _backfill_pr(org, t, source, dry_run=dry_run)
    else:
        error = await _backfill(org, t.rows_namespace, t.doc_namespace, source_uri, dry_run)
    if error:
        return [], error
    every: list[LineageEdge] = []
    paired = await _edge_rows(
        org, t.rows_namespace, t.doc_namespace, source_uri, _OWN_EDGE_STATES, seen=every
    )
    rows = [row for row, _edge in paired]
    tagged = sorted({x for r in rows for x in r.tags if x.startswith("repo:")} - {t.repo_tag})
    if tagged:
        names = await _readable_names(org, set(tagged))
        linked_to = ", ".join(names.get(x, x) for x in tagged)
        return [], (
            f"this document's decisions are linked to a repository ({linked_to}); run with "
            "its --repo and --into source, or delete them first"
        )
    # Where an earlier run may have written them: beside the document, the named
    # repository's trunk, or the trunk of the branch namespace the document is in.
    places = [t.doc_namespace, t.code_namespace, trunk_namespace_of(org, t.doc_namespace)]
    # _target checked the first two; a branch's trunk is new here.
    checked = {t.doc_namespace, t.code_namespace}
    for other in dict.fromkeys(ns for ns in places if ns and ns != t.rows_namespace):
        if other not in checked and not await _may(org, other, Role.VIEWER):
            # Neither the trunk's name nor whether rows are there is the caller's to learn.
            return [], "this document's namespace belongs to a repository you may not read"
        if await _rows_elsewhere(org, other, t.doc_namespace, source_uri):
            return [], (
                f"this document's decisions are in {org}/{other}; run as the run that wrote "
                "them (with no --repo, or its --repo and --into), or delete them there first"
            )
    lineage.edges = {row.memory_key: edge for row, edge in paired}
    lineage.cited = {e.key[4]: e for e in every}
    # Sequential, as the rows were read: a replica without a row's newest version would
    # answer no author, and the run would read its own row as frozen.
    with own_write_reads():
        lineage.authors = await decision_sources.content_authors(
            org, t.rows_namespace, [(r.memory_key, row_content_sha256(r)) for r in rows]
        )
    lineage.reviews = await _review_guards(org, t.rows_namespace, every, rows)
    return await _own_records(org, t.rows_namespace, rows), ""


async def _stated_texts(
    org: str,
    t: Target,
    source: ExtractSource,
    own: list[tuple[MemoryRow, dict[str, Any]]],
    edges: Mapping[str, LineageEdge],
) -> dict[str, Mapping[str, str]]:
    """key -> the text fields of what this document stated of each of the extractor's rows
    on it whose edge names versions: the newest-said of the versions or the proposal its
    edge names, each of the writer its edge names. The support check judges them in place
    of the row's current record. A proposal is read in any state: one a later proposal
    superseded, or a reviewer declined, is still what this document stated, so a document
    that still states it places nothing again. One record read and one proposal read."""
    from server.memory.app.decision_versions_read import record_texts

    own_keys = {row.memory_key for row, _record in own}
    named = {k: set(e.record_ids) for k, e in edges.items() if e.record_ids and k in own_keys}
    if not named:
        return {}
    writers = [(k, *edges[k].key[1:4]) for k in sorted(named)]
    with decision_reads():
        held = await records.kind_record_history(org, t.rows_namespace, SCHEMA_NAME, writers)
        proposed = await decision_proposals.of_document(org, t.doc_namespace, [source.source_uri])
    # The stamp of each version or proposal the edge names, and its texts by its id.
    stamps: dict[str, list[decision_versions.VersionStamp]] = defaultdict(list)
    texts: dict[str, Mapping[str, str]] = {}
    for r in held:
        if r.identity == edges[r.memory_key].key[1:4] and r.record_id in named[r.memory_key]:
            stamps[r.memory_key].append(decision_versions.stamp_of(r))
            texts[r.record_id] = record_texts(svc.parse_record_json(r.record_json))
    for p in proposed:
        key = p.key[4]
        if p.proposal_id in named.get(key, ()) and p.key == edges[key].key:
            stamps[key].append(
                decision_versions.VersionStamp(
                    p.proposal_id, as_aware_utc(p.said_at), as_aware_utc(p.created_at)
                )
            )
            texts[p.proposal_id] = record_texts(svc.parse_record_json(p.record_json))
    return {k: texts[decision_versions.oldest_first(s)[-1].record_id] for k, s in stamps.items()}


async def _backfill(
    org: str, namespace: str, doc_namespace: str, source_uri: str, dry_run: bool
) -> str:
    """Give the extractor's rows in `namespace` citing this document that have no lineage
    edge of their own at it (an older build mined them, or their edge write failed) the
    edge the lineage worker would, so the run reads them where they are; why the run
    must not go on, or ''. A dry run writes no edge: it stops when the backfill would
    write one, since it would read that row as another writer's. A row whose address
    holds an earlier incarnation's refused or erasure-marked edge gets no edge from
    either, so it does not stop a dry run."""
    from server.memory.app import decision_cascade

    doc = (doc_namespace, source_uri)
    wanted = await decision_cascade.backfill_cited(org, namespace, doc, dry_run=dry_run)
    if dry_run and wanted:
        return (
            f"this document's decisions in {org}/{namespace} have no lineage edge yet; run "
            "with --apply, which writes them first, or once the lineage worker has"
        )
    return ""


# not a setting: a PR's read writes at most dx.PR_MAX_CANDIDATES rows
PR_BACKFILL_MAX: Final = 100


async def _backfill_pr(org: str, t: Target, source: ExtractSource, *, dry_run: bool) -> str:
    """Give each extractor row in the trunk whose citation is exactly this PR and that has
    no own edge at it the live edge its read would have written, without quotes, so the
    run reads it as its own; why the run must not go on, or ''. The knowledge backfill
    and the lineage worker read `knowledge:` citations only, so a row whose edge write
    failed would read as another writer's for good. A merged PR's description is always
    there, so no head is read. A dry run writes nothing and stops when an edge is owed, as
    `_backfill` does for a document, and a run whose edge write fails stops too, so the
    row is never read as another writer's. The run's `_record_edges` then rewrites the
    edge with its quotes (`edge_wanted`: a live edge that differs)."""
    keys = await decision_sources.unbacked_keys(
        org,
        t.rows_namespace,
        PR_BACKFILL_MAX,
        doc=(t.doc_namespace, source.source_uri),
        exact=True,
    )
    if not keys:
        return ""
    if dry_run:
        return (
            f"this pull request's decisions in {org}/{t.rows_namespace} have no lineage "
            "edge yet; run with --apply, which writes them first"
        )
    idents = [(org, t.rows_namespace, EXTRACTOR_AGENT, "-", "-", k) for k in keys]
    rows = await memory_rows_by_identity_keys(idents, sequential=True)
    mined = [
        (
            row,
            replace(
                decision_lineage.fresh_edge(
                    org,
                    row,
                    doc_namespace=t.doc_namespace,
                    source_uri=source.source_uri,
                    section="",
                    doc_revision=source.revision,
                    doc_metadata=source.metadata,
                    quotes=(),
                    check_flags=(),
                ),
                doc_user_id=source.owner,
            ),
        )
        for row in rows.values()
        if row.source_resource_id == source.source_uri
    ]
    try:
        await decision_lineage.record_mined(org, mined)
    except Exception as e:  # noqa: BLE001 — reported as the run's error, before any model call
        log.warning("decisions extract: edges of %s not backfilled: %s", source.source_uri, e)
        return (
            f"could not write the lineage edges of this pull request's decisions in "
            f"{org}/{t.rows_namespace}: {_refusal(e)}"
        )
    return ""


@dataclass(frozen=True, slots=True)
class _Deleted:
    """A decision a person deleted that this source stated: its key, category and
    scenario, and its last record's statement (`dx.stored_statement`)."""

    key: str
    category: str
    scenario: str
    statement: str


async def _deleted_by_person(
    org: str, t: Target, source: ExtractSource, lineage: _Lineage
) -> list[_Deleted]:
    """The extractor's keys whose newest version is a principal's delete of the row their
    `live` edge at this source names (`lineage.deleted_by_principal`), while the source
    still holds the edge's outcome quote: the decision a person deleted, stated again in
    the same words. Matched later by key or by the support check's `same_as`, so a read
    that words the scenario otherwise or quotes another span of the same text still finds
    it. A key with a live row of its own here is not looked up, and neither is one whose
    outcome quote the source no longer holds: it now states the decision in other words.
    Not capped: a key match takes no prompt room, and `_candidates` caps what the model
    reads; a key left out would be written again over the person's delete."""
    texts = [c.text for w in source.windows for c in w.chunks]
    quoted = [
        k
        for k, e in lineage.cited.items()
        if k not in lineage.edges
        and e.state == "live"
        and e.quotes
        and dx.find_span(e.quotes[0].text, texts)
    ]
    if not quoted:
        return []
    with own_write_reads():
        last = await decision_sources.last_versions(org, t.rows_namespace, quoted)
        gone = [
            k
            for k in quoted
            if (v := last.get(k)) is not None
            and deleted_by_principal(lineage.cited[k], v.memory_id, v.tombstoned, v.trace)
        ]
        history = (
            await records.held_decision_record_history(org, t.rows_namespace, gone) if gone else {}
        )
    out: list[_Deleted] = []
    for key in gone:
        if (h := history.get(key)) is not None:
            rec = svc.parse_record_json(h.newest_json)
            category, scenario = str(rec.get("category") or ""), str(rec.get("scenario") or "")
            out.append(_Deleted(key, category, scenario, dx.stored_statement(rec)))
    return out


async def _rows_elsewhere(org: str, other: str, doc_namespace: str, source_uri: str) -> bool:
    """A live extractor row in `other` cites this document: through its own edge, or with
    none yet where the backfill would give it one. That edge is counted, not written: the
    run writes only where its rows go, and a dry run answers as --apply does. An edge
    alone, or an earlier incarnation's, is no row there."""
    from server.memory.app import decision_cascade

    states = ("live", "kept", "retired", "refused")
    if await _edge_rows(org, other, doc_namespace, source_uri, states):
        return True
    doc = (doc_namespace, source_uri)
    return bool(await decision_cascade.backfill_cited(org, other, doc, dry_run=True))


async def _readable_names(org: str, tags: set[str]) -> dict[str, str]:
    """`repo:<id>` tag -> owner/name of each of `tags`' repositories the caller may read;
    another stays a tag, as `_target` answers for a repository the caller may not read."""
    from server.code.app.repo_scope import repo_names

    out: dict[str, str] = {}
    for tag, (name, trunk) in repo_names(org).items():
        if tag not in tags:
            continue
        try:
            # Only the message's wording rides on it, not the refusal.
            readable = await row_in_scope(org, trunk, Role.VIEWER, hides_answer=False)
        except Exception as e:  # noqa: BLE001 — a name that cannot be checked stays a tag
            log.warning("decisions extract: access check on %s failed (closed): %s", trunk, e)
            readable = False
        if readable:
            out[tag] = name
    return out


async def _own_records(
    org: str, namespace: str, rows: list[MemoryRow]
) -> list[tuple[MemoryRow, dict[str, Any]]]:
    """Each of the extractor's rows with the record its key holds, where that record is
    the extractor's own: another identity's record of the key, active or superseding
    ours, says nothing about whether our row's text still stands."""
    out: list[tuple[MemoryRow, dict[str, Any]]] = []
    for row in rows:
        writer = await live_writer_record(org, namespace, row.memory_key)
        if writer is not None and _is_extractor(writer.agent, writer.user_id, writer.session_id):
            out.append((row, svc.parse_record_json(writer.record_json)))
    return out


def _known_decisions(own: list[tuple[MemoryRow, dict[str, Any]]]) -> list[tuple[str, str, str]]:
    """(key, category, scenario) of the extractor's decisions on this document, pinned or
    not, for the read prompt, whose keys a still-recorded decision keeps, and for the
    support check, which reads each row's statement. At most
    memory_decision_extract_known_max of them, to bound the prompts; a row past the cap
    gets no verdict and stays."""
    from server.settings import settings

    known = [
        (row.memory_key, str(record.get("category") or ""), str(record.get("scenario") or ""))
        for row, record in own
    ]
    return known[: settings.memory_decision_extract_known_max]


async def _call(
    llm: Any,
    system: str,
    user: str,
    section: str,
    report: ExtractReport,
    *,
    cap: int,
    stage: str,
    deadline: float | None,
) -> tuple[str, str] | None:
    """(reply text, stop reason) of one model call of the run under `stage`, a read or a
    support check, capped at `cap` output tokens, or None when it is lost: held for the
    org (`report.held`), past `deadline` (`report.out_of_time`), or failed, a dropped line
    marked `refused` under `section`."""
    label = "the support check" if stage == "decision_support" else "the model call"

    def late() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    if late():
        report.out_of_time = True
        return None
    left = None if deadline is None else deadline - time.monotonic()
    try:
        with llm_stage(stage):
            async with asyncio.timeout(left):
                res = await llm.complete(
                    system, user, max_tokens=cap, response_format={"type": "json_object"}
                )
    except customer.HOLDS as e:
        # Every later call of the run would be held too: the run stops.
        report.held = e
        return None
    except (httpx.HTTPError, TimeoutError, LoomServerError) as e:
        if late():
            report.out_of_time = True
            return None
        # A provider error, a timeout or a refused call loses this window only.
        report.dropped.append(Dropped(section, f"{label} failed: {type(e).__name__}", refused=True))
        return None
    return res.text, res.stop_reason


async def _read_window(
    llm: Any,
    system: str,
    body: str,
    section: str,
    report: ExtractReport,
    *,
    deadline: float | None = None,
    profile: dx.Profile = "design_doc",
    categories: Sequence[str] = (),
    recorded: Sequence[tuple[str, str]] = (),
) -> list[dx.Candidate] | None:
    """The model's candidates for one window, sent as `body` (`_Sent`), or None when the
    read is lost (`_call`) or its reply is unreadable, a dropped line marked `refused`
    under `section`. A conversation's reply is read with its `categories` and the
    decisions `recorded` from it (`dx.parse_candidates` under `profile`)."""
    from server.llm.json_text import strip_code_fence

    # Read once per call: the override is live, and a cut reply names the cap it used.
    cap = llm_max_tokens("decision_extract")
    got = await _call(
        llm,
        system,
        body,
        section,
        report,
        cap=cap,
        stage="decision_extract",
        deadline=deadline,
    )
    if got is None:
        return None
    text, stop = got
    cands = dx.parse_candidates(
        strip_code_fence(text), profile=profile, categories=categories, recorded=recorded
    )
    if cands is None:
        report.dropped.append(
            Dropped(section, _unread_reply(stop, cap, "decision_extract"), refused=True)
        )
    return cands


async def _read_support(
    llm: Any,
    sent: _Sent,
    grounded: list[tuple[dx.Candidate, str, list[str]]],
    stored: list[tuple[str, str]],
    section: str,
    report: ExtractReport,
    *,
    profile: dx.Profile,
    deadline: float | None = None,
) -> dx.Verdicts | None:
    """The support check's verdicts on one window's grounded candidates and the stored
    statements, over the text its read was sent, or None when the call is lost (`_call`)
    or its reply is unreadable, a dropped line marked `refused` under `section`."""
    from server.llm.json_text import strip_code_fence

    cands = [c for c, _s, _t in grounded]
    user = dx.support_prompt(sent.body, cands, stored, profile=profile)
    deleted = any(key.startswith(dx.DELETED_ID_PREFIX) for key, _s in stored)
    cap = llm_max_tokens("decision_support")
    got = await _call(
        llm,
        dx.support_system(bool(stored), profile=profile, deleted=deleted),
        user,
        section,
        report,
        cap=cap,
        stage="decision_support",
        deadline=deadline,
    )
    if got is None:
        return None
    text, stop = got
    verdicts = dx.parse_support(strip_code_fence(text), {key for key, _s in stored})
    if verdicts is None:
        reason = "support check: " + _unread_reply(stop, cap, "decision_support")
        report.dropped.append(Dropped(section, reason, refused=True))
    return verdicts


@dataclass
class _Kept:
    """The candidates kept so far in a run, and the support check's verdicts on the
    extractor's stored rows."""

    max_per_section: int
    # (candidate, its section, the texts it was checked against)
    kept: list[tuple[dx.Candidate, str, list[str]]] = field(default_factory=list)
    per_section: dict[str, int] = field(default_factory=dict)
    keys: set[str] = field(default_factory=set)
    # Kept outcome, whitespace and case aside -> its key: windows that overlap read one
    # decision twice.
    outcomes: dict[str, str] = field(default_factory=dict)
    # stored key -> each window's verdict, in the order the windows were checked
    verdicts: dict[str, list[bool]] = field(default_factory=dict)
    # stored key -> the verdict over the document (`_verdict`): True stated, False no
    # longer stated (every window, twice), None not judged
    still: dict[str, bool | None] = field(default_factory=dict)
    # stored key -> the key of a candidate that restates it
    heirs: dict[str, str] = field(default_factory=dict)
    # stored key -> (a window's verdict, the candidate key that window named), settled
    # into `heirs` with the verdict (`_confirm_gone`)
    heir_votes: dict[str, list[tuple[bool, str]]] = field(default_factory=dict)
    # Keys this run recorded (written or revised), which can take a retired row's place.
    recorded: set[str] = field(default_factory=set)
    # The keys of the document's own rows, of the run's new decisions and of the store's
    # decisions of the run's scope a candidate restates (`_take_revised`): one recorded
    # at its key's disambiguated form holds that form (`key_of`).
    taken: set[str] = field(default_factory=set)
    # The candidate keys `_take_revised` read, which a later window does not read again,
    # and whether a decision of the run's scope may stand at a disambiguated key, read at
    # its first such window (`decision_scope_keys.may_be_disambiguated`): with none, no
    # key is read there.
    revisions_read: set[str] = field(default_factory=set)
    disambiguated_here: bool | None = None
    # Candidate keys that write nothing (`_held`): a candidate the support check names as
    # a line of the PR's unedited block, as a team decision a run linked to the PR
    # recorded, or as a decision a person deleted; `deleted` starts with the deleted keys.
    in_block: set[str] = field(default_factory=set)
    in_runs: set[str] = field(default_factory=set)
    deleted: set[str] = field(default_factory=set)
    # The run's own rows on this document (`_Lineage`): key -> its edge here, and key ->
    # the author of its current content.
    edges: dict[str, LineageEdge] = field(default_factory=dict)
    authors: dict[str, str] = field(default_factory=dict)
    # key -> the text fields of the version this document's edge names, which the support
    # check judged in place of the row's current record (`_stated_texts`)
    stated: dict[str, Mapping[str, str]] = field(default_factory=dict)
    # Every key this document holds an edge on, in any state but deleted
    # (`_Lineage.cited`), and every key this run handled: a candidate is never placed
    # onto one of them.
    cited: set[str] = field(default_factory=set)
    # Keys of decisions this document is one of several sources of, now states otherwise
    # and had that statement placed onto as a change this run (`_a_source`): its edge now
    # supports the change, and the retire step retires the versions it no longer
    # supports, though a candidate named them. A change not placed leaves the key to the
    # next run, the row and this document's edge as they are.
    placed_onto: set[str] = field(default_factory=set)
    # Keys of decisions this document is one of several sources of and still states
    # (`_a_source`): its edge is refreshed as an unchanged row's is, still naming the
    # versions it supports.
    restating: set[str] = field(default_factory=set)
    # The placement's model call (`_lineage_call`), set before the writes of a run that
    # places its candidates; None leaves every candidate new.
    classify: placing.Classify | None = None
    # Keys of the run's own rows on this source (`_read_own`), less those a person marked
    # wrong: the source's decisions that `max_candidates` counts.
    own_keys: set[str] = field(default_factory=set)
    # What people's reviews of the document's decisions forbid the run (`_Lineage`).
    reviews: _ReviewGuards = field(default_factory=lambda: _ReviewGuards())
    # The mined document as the run read it, set before the writes.
    located: Located | None = None
    # Whether the run mines a rolling copy the decision mining worker recorded
    # (`Target.window_end`), set before the writes: the retire step stamps this document's
    # edges it lets go of (`_stamp_window`).
    rolling: bool = False
    # key -> the located quotes of the candidate written under it, outcome first
    quotes: dict[str, tuple[Quote, ...]] = field(default_factory=dict)
    # key -> the people a conversation's quotes state of the candidate kept under it
    # (`_stated_people`)
    people: dict[str, People] = field(default_factory=dict)
    # key -> the decision of another scope that the decision the run writes or leaves
    # standing under it states again or changes (`placing.scope_match`), joined by a link
    # once the run's writes are done
    scope_links: dict[str, placing.ScopeMatch] = field(default_factory=dict)
    # Keys of decisions found standing whose comparison with the link scopes was deferred
    # to a mining of the same revision: their sets are held back.
    undecided: set[str] = field(default_factory=set)
    # key -> the decisions of other link scopes its comparison could not be shown
    # (`placing.ScopeCompared.unseen`), whose own mining the run asks to compare them again
    # once its writes are done (`placing.ask_compare`)
    asks: dict[str, tuple[MemoryRow, ...]] = field(default_factory=dict)
    # Keys of this document's decisions the run compared with the link scopes again
    # (`_compare_again`): an ask another scope made for one is answered.
    compared: set[str] = field(default_factory=set)
    # Whether the run sends lineage links (`decision_lineage_links.ready`), read once.
    links: bool = False
    # Keys of `edges` whose edge here runs no `decided_in` link yet, each with when the
    # decision's current version was said (`decision_lineage_links.unlinked`); None while
    # unread.
    unlinked: dict[str, datetime] | None = None
    # The namespaces of the run's link scopes (`placing.link_scopes`), read once for a run
    # that places its candidates; None when they could not be read.
    link_scopes: tuple[str, ...] | None = ()

    def key_of(self, t: Target, category: str, scenario: str) -> str:
        """The key of the run's decision with `category` and `scenario`: `t`'s, or its
        disambiguated form when the decision holds that one (`taken`), recorded there while
        another store of the collection held the key."""
        key = t.key_of(category, scenario)
        moved = disambiguated(key, t.scope)
        return moved if moved in self.taken else key


@dataclass(frozen=True, slots=True)
class _Sent:
    """One window as the run sends it: the window and the user message both its read and
    its support checks carry, with a PR description's fence token ('' for a document)."""

    window: Window
    body: str
    token: str = ""

    @property
    def section(self) -> str:
        return dx.breadcrumb(self.window.chunks[0].section_path)

    def texts(self) -> list[str]:
        """The window's texts as grounding reads them: a PR description's without the
        lines its fence removed, which the model never saw."""
        texts = [c.text for c in self.window.chunks]
        return [dx.unfenced(t, self.token) for t in texts] if self.token else texts


def _fence_token() -> str:
    """The token of one window's fence: 8 hex, drawn per window."""
    return secrets.token_hex(4)


@dataclass(frozen=True, slots=True)
class Located:
    """The mined document's text to locate quotes in ('' when it was served without its
    hidden passages), turn map (None for a document, or a map not read), kind
    (`lineage.origin_of`) and item time."""

    doc_text: str
    turn_map: TurnMap | None
    origin: str
    item_time: datetime | None
    # The versions gate (`decision_gates.versions_ready`), read once a run: every live
    # server keeps one record per mined decision and serves the email and issue origins,
    # so candidates are placed, edges carry their lineage columns and every mined decision
    # stores when it was said.
    widened: bool = False


def _quotes(cand: dx.Candidate, loc: Located | None) -> tuple[Quote, ...]:
    """The candidate's quotes as its edge stores them, outcome first, located in the
    document's text and turn map when the run read them."""
    return locate_quotes(cand.quotes(), loc.doc_text if loc else "", loc.turn_map if loc else None)


def _verdict(verdicts: list[bool], windows: int) -> bool | None:
    """One stored row's verdict over a document read in `windows` windows: stated when any
    window states it (one window may hold what another does not), no longer stated only
    when every window said so, else not judged."""
    if any(verdicts):
        return True
    # No window read is no verdict, never a "gone" from no check at all.
    return False if windows and len(verdicts) == windows else None


async def _confirm_gone(
    read_support: Callable[..., Coroutine[Any, Any, dx.Verdicts | None]],
    wins: list[_Sent],
    stored: list[tuple[str, str]],
    state: _Kept,
    report: ExtractReport,
) -> None:
    """Settle each stored row's verdict (`_verdict`), and read the rows found no longer
    stated once more, without candidates: a row stays no longer stated only when this
    second check agrees in every window, since the retire step deletes on that verdict. A
    second check that is lost, or leaves a row out, leaves it not judged. A row's heir is
    named by a window that states it when one does: a window without its text may name
    another decision."""
    for key, _text in stored:
        state.still[key] = _verdict(state.verdicts.get(key, []), len(wins))
        votes = state.heir_votes.get(key, [])
        if state.still[key]:
            # A window that states the row names its restatement; another may not hold it.
            named = [heir for still, heir in votes if still]
        else:
            named = [heir for _still, heir in votes]
        if named:
            state.heirs[key] = named[0]
    gone = [(key, text) for key, text in stored if state.still[key] is False]
    if not gone:
        return
    again: dict[str, list[bool]] = {}
    for w in wins:
        verdicts = await read_support(w, [], gone, w.section, report)
        if report.reads_stopped():
            break
        if verdicts is None:
            continue
        for key, (still, _heir) in verdicts.stored.items():
            again.setdefault(key, []).append(still)
    for key, _text in gone:
        # Gone only when the second check agrees; a split between the two is no verdict.
        if _verdict(again.get(key, []), len(wins)) is not False:
            state.still[key] = None


_EMPTY_REPLY = "the model's reply held no decision; the window was read once more"


async def _candidates(
    org: str,
    t: Target,
    source: ExtractSource,
    max_per_section: int,
    report: ExtractReport,
    known: list[tuple[str, str, str]],
    statements: dict[str, str],
    deleted: list[_Deleted],
    deadline: float | None = None,
) -> tuple[_Kept, int]:
    """The run's kept candidates and verdicts (`_Kept`), and how many windows the model
    answered with a readable reply. Each window is read, its candidates grounded in its
    text (`dx.ground`, `dx.ground_pr` for a PR description), and the support check run
    over them and over the stored statements: the extractor's rows (`statements`, key ->
    statement), and beside them the PR's unedited block lines, its linked runs' team
    decisions and the decisions a person deleted (`deleted`), each of which a candidate
    restating it writes nothing. A candidate kept passes the check, is no duplicate,
    fits decision.record, and, from a source without `max_candidates` (which
    `_write_kept` applies), is within `max_per_section` for its section.

    A window gets at most one extra read: when its reply holds no decision though its
    text is more than a caption. A window whose support check is lost keeps nothing and
    gives no verdict."""
    from server.llm.client import get_llm_client
    from server.settings import settings

    llm = get_llm_client()
    profile = source.profile
    # The model reads up to the known cap of them; every key is held (`_held`).
    shown = deleted[: settings.memory_decision_extract_known_max]
    asked = [(c, sc) for _k, c, sc in known] + [(d.category, d.scenario) for d in shown]
    system = dx.system_prompt(max_per_section, asked, profile=profile, categories=source.categories)
    # A conversation's reply takes the namespace's categories; a candidate that restates a
    # decision already recorded from it keeps that decision's category, so a list edited
    # since leaves its key as it was.
    read = functools.partial(
        _read_window,
        llm,
        system,
        deadline=deadline,
        profile=profile,
        categories=source.categories,
        recorded=asked,
    )
    read_support = functools.partial(_read_support, llm, profile=profile, deadline=deadline)
    state = _Kept(max_per_section, deleted={d.key for d in deleted}, taken=set(statements))
    stored = [(key, statements[key]) for key, _c, _s in known]
    # Read only with candidates to compare them to: none of them is the extractor's row.
    others = (
        [(f"{dx.BLOCK_ID_PREFIX}{i}", claim) for i, claim in enumerate(source.block_claims)]
        + [(f"{dx.RUN_ID_PREFIX}{i}", st) for i, st in enumerate(source.run_statements)]
        + [(f"{dx.DELETED_ID_PREFIX}{i}", d.statement) for i, d in enumerate(shown)]
    )
    sent = [_sent(source, w) for w in source.windows]
    answered = 0
    # Not gated here by the namespace's cost cap: the operator's command spends as asked,
    # and the sync worker checks the cap before each document.
    for w in sent:
        cands = await read(w.body, w.section, report)
        if report.reads_stopped():
            break
        if cands == [] and dx.more_than_a_caption("\n\n".join(c.text for c in w.window.chunks)):
            report.retried.append(Retried(w.section, _EMPTY_REPLY))
            cands = await read(w.body, w.section, report)
        if report.reads_stopped():
            break
        if cands is None:
            continue
        answered += 1
        grounded = _ground_window(w, cands, report, profile)
        if not grounded and not stored:
            continue
        compared = stored + others if grounded else stored
        verdicts = await read_support(w, grounded, compared, w.section, report)
        if report.reads_stopped():
            break
        if verdicts is not None:
            support = _support_checked(source, grounded, verdicts)
            try:
                await _take_revised(org, t, [c for c, _notes in support if c is not None], state)
            except _REPORTED_ERRORS as e:
                # Before any of the window's keys is kept: a decision recorded at its
                # disambiguated key would be placed, and written, beside it.
                report.error = f"could not read the keys its decisions stand at: {_refusal(e)}"
                break
            _check_window(org, t, source, grounded, support, verdicts, state, report)
    if not report.reads_stopped() and not report.error:
        await _confirm_gone(read_support, sent, stored, state, report)
    if report.held is not None:
        report.error = _held_error(org, report.held)
    elif report.out_of_time:
        report.error = "the run's time to read the document ran out; nothing was written"
    return state, answered


def _support_checked(
    source: ExtractSource,
    grounded: list[tuple[dx.Candidate, str, list[str]]],
    verdicts: dx.Verdicts,
) -> list[tuple[dx.Candidate | None, list[str]]]:
    """Each of a window's `grounded` candidates as the support check keeps it, with only
    its supported claims, or None when it is dropped, and what was left out
    (`dx.supported`). A decision read from a PR description is kept only with a
    supported reason."""
    out: list[tuple[dx.Candidate | None, list[str]]] = []
    for i, (cand, _section, _texts) in enumerate(grounded):
        checked, notes = dx.supported(i, cand, verdicts)
        if checked is not None and source.profile == "pr_description" and not checked.reasons:
            notes.append(dx.PR_NO_SUPPORTED_REASON)
            checked = None
        out.append((checked, notes))
    return out


async def _take_revised(org: str, t: Target, kept: list[dx.Candidate], state: _Kept) -> None:
    """Add to `state.taken` the disambiguated key of each of a window's `kept` candidates,
    those the support check keeps (`_support_checked`), whose decision of the run's scope
    stands there (`revised_keys`), before any of their keys is read, so the run places and
    reconciles it at the key its record revises. A key the run already holds or read, or
    that names nothing, is not read: one read for the window's keys, none without one or
    while no decision of the run's scope may stand at a disambiguated key, which the run's
    first window with a key reads (`may_be_disambiguated`): a per-item decision may, and
    a decision of a collection that has had a mirror, which an earlier build recorded at
    its disambiguated key while that mirror held the plain one."""
    keys: set[str] = set()
    for cand in kept:
        try:
            key = state.key_of(t, cand.category, cand.scenario)
        except ValueError:
            continue  # nothing to key on: `_duplicate_or_unfit` drops it
        if key not in state.taken and key not in state.revisions_read:
            keys.add(key)
    if not keys:
        return
    if state.disambiguated_here is None:
        state.disambiguated_here = await may_be_disambiguated(org, t.scope)
    if state.disambiguated_here:
        state.taken |= await revised_keys(org, keys, t.scope)
    state.revisions_read |= keys


def _sent(source: ExtractSource, w: Window) -> _Sent:
    """One window as sent: a PR description's fenced with a token of its own."""
    if source.profile == "pr_description":
        token = _fence_token()
        return _Sent(w, dx.pr_user_prompt(w, source.title, token=token), token)
    return _Sent(w, dx.user_prompt(w, source.title))


def _ground_window(
    w: _Sent, cands: list[dx.Candidate], report: ExtractReport, profile: dx.Profile
) -> list[tuple[dx.Candidate, str, list[str]]]:
    """(candidate, its section, the window's texts) for each candidate whose outcome has
    a quote in the window's text (`_Sent.texts`), for a document outside a recap
    section, its claims grounded (`dx.ground`; for a PR description `dx.ground_pr`, which
    needs a quoted reason); each dropped candidate and left-out claim reported."""
    texts = w.texts()
    pr = profile == "pr_description"
    ground = dx.ground_pr if pr else dx.ground

    def section_of(quote: str) -> str:
        # Located by the text's own span: a stored quote is on one line, without labels.
        return dx.quote_section(w.window, dx.find_span(quote, texts) or quote)

    out: list[tuple[dx.Candidate, str, list[str]]] = []
    for cand in cands:
        grounded, notes = ground(cand, texts)
        section = section_of(grounded.quote if grounded else cand.quote)
        for note in notes:
            report.dropped.append(Dropped(section, note, cand.quote))
        if grounded is None:
            continue
        # A document's recap restates a decision made elsewhere: it locates none. A PR's
        # Summary states the change itself.
        evidence = [q for q in grounded.evidence if pr or not dx.in_recap(section_of(q))]
        if not evidence:
            report.dropped.append(Dropped(section, dx.RECAP, cand.quote))
            continue
        grounded = replace(grounded, evidence=evidence)
        out.append((grounded, section_of(grounded.quote), texts))
    return out


def _check_window(
    org: str,
    t: Target,
    source: ExtractSource,
    grounded: list[tuple[dx.Candidate, str, list[str]]],
    support: list[tuple[dx.Candidate | None, list[str]]],
    verdicts: dx.Verdicts,
    state: _Kept,
    report: ExtractReport,
) -> None:
    """Keep each grounded candidate of one window that the support check keeps
    (`support`, from `_support_checked`), with only its supported claims, in `state`,
    reporting each dropped one and each left-out claim; and record the window's verdicts
    on the stored rows. A verdict on a block line, a run's decision or a deleted decision
    is no stored row's: the candidate it names as the same is held (`_held`)."""
    keys: dict[int, str] = {}
    for i, ((cand, section, texts), (checked, notes)) in enumerate(
        zip(grounded, support, strict=True)
    ):
        for note in notes:
            report.dropped.append(Dropped(section, note, cand.quote))
        if checked is None:
            continue
        reason, key = _duplicate_or_unfit(org, t, source, checked, section, state)
        outcome = collapse_ws(checked.outcome).casefold()
        if reason:
            report.dropped.append(Dropped(section, reason, cand.quote))
            # A restatement names a kept decision: the earlier one with this key or outcome.
            if key in state.keys:
                keys[i] = key
            elif outcome in state.outcomes:
                keys[i] = state.outcomes[outcome]
            continue
        keys[i] = key
        state.per_section[section] = state.per_section.get(section, 0) + 1
        state.keys.add(key)
        state.outcomes[outcome] = key
        state.kept.append((checked, section, texts))
        if source.profile == "discussion":
            state.people[key] = _stated_people(checked, source.located)
    # Tested with `is not None`: a set that is still empty is falsy.
    named = {
        dx.BLOCK_ID_PREFIX: state.in_block,
        dx.RUN_ID_PREFIX: state.in_runs,
        dx.DELETED_ID_PREFIX: state.deleted,
    }
    for key, (still, heir) in verdicts.stored.items():
        into = next((held for prefix, held in named.items() if key.startswith(prefix)), None)
        if into is not None:
            if heir is not None and heir in keys:
                into.add(keys[heir])
            continue
        state.verdicts.setdefault(key, []).append(still)
        if heir is not None and heir in keys and keys[heir] != key:
            state.heir_votes.setdefault(key, []).append((still, keys[heir]))


def _duplicate_or_unfit(
    org: str, t: Target, source: ExtractSource, cand: dx.Candidate, section: str, state: _Kept
) -> tuple[str, str]:
    """(why a candidate the support check kept is still dropped, or ''; its key)."""
    try:
        key = state.key_of(t, cand.category, cand.scenario)
    except ValueError:
        # No letter or digit (punctuation, symbols or marks alone): nothing to key on.
        return "no letters or digits to build a key from", ""
    if key in state.keys:
        return "same key as an earlier candidate", key
    if collapse_ws(cand.outcome).casefold() in state.outcomes:
        return "same decision as an earlier candidate", key
    if not _fits(org, t, source, cand, section):
        # Checked before it takes a slot, a key or a code lookup.
        return "does not fit decision.record", key
    # A source with a cap of its own (a PR) is capped as it writes, after its holds: a
    # candidate restating its block takes no place.
    if not source.max_candidates and state.per_section.get(section, 0) >= state.max_per_section:
        return f"the section already has --max-per-section {state.max_per_section}", key
    return "", key


def _record_input(
    org: str,
    t: Target,
    source: ExtractSource,
    cand: dx.Candidate,
    section: str,
    files: list[str],
) -> DecisionRecordInput:
    """The decision.record input for a candidate; raises ValidationError when it does not
    fit the op's field limits (`_fits` checks first). A decision the document gives no
    reason for is recorded with its outcome as its reasoning, which its statement reads
    as no stated reason. A decision read from a PR description is always proposed."""
    tags = [*source.tags, *([CONSTRAINT_TAG] if cand.is_constraint else [])]
    if t.row_tag:
        tags.append(t.row_tag)
    return DecisionRecordInput(
        org=org,
        namespace=t.rows_namespace,
        agent=EXTRACTOR_AGENT,
        category=cand.category,
        scenario=cand.scenario,
        reasoning=cand.reasoning or cand.outcome,
        outcome=cand.outcome,
        # As decision.record will keep them (deduplicated once cut, at most
        # MAX_ALTERNATIVES), but uncut.
        alternatives=svc.clean_alternatives(cand.rejected(), cut=False),
        confidence=EXTRACTED_CONFIDENCE,
        stage="proposed" if source.profile == "pr_description" else cand.stage,
        tags=tags,
        files=files,
        source_class=source.source_class,
        valid_at=source.valid_at,
        source_resource_id=source.cite(t.doc_namespace, section),
    )


def _fits(org: str, t: Target, source: ExtractSource, cand: dx.Candidate, section: str) -> bool:
    """The candidate fits decision.record's field limits. Checked with no files: the files
    a run adds pass through normalize_files, capped at the FileRefs limits, so they never
    make a fitting candidate unfit."""
    try:
        _record_input(org, t, source, cand, section, [])
    except ValidationError:
        return False
    return True


def record_body(inp: DecisionRecordInput) -> dict[str, Any]:
    """The decision.record request a human can send as it is, less each field left empty
    at its default: an SDK counts every field present as sent, and one an earlier server
    does not take would read as not applied."""
    skip = {"caused_by", "influenced_by", "valid_at"}
    body = inp.model_dump(mode="json", exclude=skip)
    changed = inp.model_dump(mode="json", exclude=skip, exclude_defaults=True)
    return {
        k: v
        for k, v in body.items()
        if (k in changed or v not in ("", None, []))
        and not (k in ("run_id", "decision_maker") and v in ("-", ""))
    }


def _same_row(row: MemoryRow, inp: DecisionRecordInput, label: LabelSet | None) -> bool:
    """The row carries the files, source and tags the candidate would write, and every
    removal of the `label` derived from its document: a row mined before its document
    passed one on is revised with it (a revision keeps the removals it has)."""
    return (
        sorted(row.files) == sorted(inp.files or [])
        and row.source_resource_id == inp.source_resource_id
        and _own_tags(row.tags) == _own_tags(inp.tags)
        and placing.carries(row, placing.label_removals(label))
    )


def _same_words(record: dict[str, Any], inp: DecisionRecordInput) -> bool:
    """The candidate words the decision as the record stores it, whitespace and case
    aside."""
    stored = [record.get(k) or "" for k in ("category", "scenario", "outcome", "reasoning")]
    given = [inp.category, inp.scenario, inp.outcome, inp.reasoning]
    flat = [collapse_ws(x).casefold() for x in [*stored, *given]]
    alts = [collapse_ws(a).casefold() for a in alternatives(record)]
    # As decision.record stores them: a long one cut and marked.
    given_alts = svc.clean_alternatives(inp.alternatives, cut=True)
    return flat[:4] == flat[4:] and alts == [collapse_ws(a).casefold() for a in given_alts]


def _in_stored_words(
    inp: DecisionRecordInput, record: dict[str, Any], row: MemoryRow
) -> DecisionRecordInput:
    """`inp` with the stored record's words and stage: a decision the text still states
    is recorded again for its row fields only, never reworded."""
    return inp.model_copy(
        update={
            "category": str(record.get("category") or inp.category),
            "scenario": str(record.get("scenario") or inp.scenario),
            "outcome": str(record.get("outcome") or inp.outcome),
            "reasoning": str(record.get("reasoning") or inp.reasoning),
            "alternatives": alternatives(record),
            "stage": svc.stage_of(PROPOSED_TAG in row.tags, record),
        }
    )


def _own_tags(tags: list[str]) -> set[str]:
    """The tags a run sets from the document and the repository, not the ones the record
    derives: a row extracted before it was linked to a repository gains its tag."""
    return {t for t in tags if t == CONSTRAINT_TAG or t.startswith("repo:")}


def _said(
    inp: DecisionRecordInput, key: str, cand: dx.Candidate, state: _Kept
) -> DecisionRecordInput:
    """`inp`, the record of `key`, with the candidate's quotes located for its edge
    (`state.quotes`) and `valid_at` = when it was said (`said_time`): the decision took
    effect then. A discussion's decision takes it always; any other once versions are
    kept (`Located.widened`), as a version placed onto it is said at its document's item
    time, so the first version and its changes are ordered on one clock."""
    loc = state.located
    quotes = _quotes(cand, loc)
    state.quotes[key] = quotes
    if loc is None or not (loc.widened or loc.origin in DISCUSSION_ORIGINS):
        return inp
    said = said_time(quotes, loc.item_time)
    if said is None and loc.origin not in DISCUSSION_ORIGINS:
        return inp  # a source's own time (a pull request's merge) stays
    return inp.model_copy(update={"valid_at": said})


class _Said(NamedTuple):
    """The turn a quote was said in as the document's own words, the quote's character
    range in them, the turn and its map: a check reads the quote's verb in the whole
    sentence around it, so a condition or a question the quote leaves out still counts."""

    text: str
    span: tuple[int, int]
    turn: Turn
    turn_map: TurnMap


def _turn_quote(quote: str, loc: Located | None) -> _Said | None:
    """The turn `quote` was said in, and where in it; None when the quote is not found in
    the document's text, runs past its turn into the next, or its turn names no speaker
    or was written by no person (a bot, an app, an integration or an agent)."""
    if not quote or loc is None or loc.turn_map is None:
        return None
    (q,) = locate_quotes([quote], loc.doc_text, loc.turn_map)
    if q.char_start is None or q.char_end is None or not q.speaker:
        return None
    turns = loc.turn_map.overlapping(q.char_start, q.char_end)
    if len(turns) != 1:
        # Two speakers' words: an `I` in them names neither for certain.
        return None
    turn = turns[0]
    if loc.turn_map.author_of(turn)[1]:
        # A deploy bot's "I'll retry it Friday" commits no person.
        return None
    span = (q.char_start - turn.char_start, min(q.char_end, turn.char_end) - turn.char_start)
    return _Said(loc.doc_text[turn.char_start : turn.char_end], span, turn, loc.turn_map)


def _agreed(quoted: str, proposed: str, speaker: str) -> str | None:
    """The name a quote gives the person it names when that is the one the model
    proposed: the speaker's label as it is, else the quote's name less its leading words
    the proposal does not name, so a capitalised opener ("Ultimately Dana") is never
    stored and never decides the match. None unless one of that name and the proposal
    names the other."""
    words = quoted.split()
    if quoted != speaker:
        while len(words) > 1 and not names_person(proposed, words[0]):
            del words[0]
    name = " ".join(words)
    return name if names_person(name, proposed) or names_person(proposed, name) else None


def _deployment_zone() -> tzinfo:
    """The time zone a quoted relative date is read in: no speaker's or source's is known,
    so the deployment's."""
    from server.settings import settings

    name = settings.deployment_time_zone
    # UTC needs no time zone database.
    return UTC if name == "UTC" else ZoneInfo(name)


def _stated_due(cand: dx.Candidate, loc: Located | None, owned: _Said) -> tuple[date | None, str]:
    """The due date a candidate's quote states, and the turn's words for it: only where
    the words are in a located quote said in the turn `owned`, the owner's commitment;
    the commitment their sentence ties them to plainly commits the proposed owner
    (`attribution.due_committer`: "Sam will review it and I'll ship it Friday" gives Sam
    no date, and neither "If the test passes, I'll ship it Friday" nor "I'll update the
    form. Legal needs it by Friday." gives anyone one); and the whole date wording the
    turn holds around them (`attribution.due_wording`: "Friday after next", never its
    "Friday") names a date (`attribution.resolve_due`), read in the deployment's time zone
    on the day the turn was said, else the day its conversation was held (a meeting page's
    turns keep no time), never the day the document was last edited. (None, '')
    otherwise."""
    said = _turn_quote(cand.due_evidence, loc) if cand.due_text else None
    if said is None or said.turn.turn_id != owned.turn.turn_id:
        return None, ""
    start, end = said.span
    found = dx.quote_range(cand.due_text, said.text[start:end])
    if found is None:
        return None, ""
    at, to = attribution.due_wording(said.text, (start + found[0], start + found[1]))
    speaker = said.turn.speaker
    committer = attribution.due_committer(said.text, at, speaker)
    if not committer or _agreed(committer, cand.owner, speaker) is None:
        return None, ""
    words = said.text[at:to]
    when = said.turn.said_at or said.turn_map.item_time
    due = attribution.resolve_due(words, when, _deployment_zone())
    return (due, words) if due else (None, "")


def _named(
    proposed: str,
    said: _Said | None,
    check: Callable[[str, str, tuple[int, int]], tuple[str, ...]],
) -> PersonRef | None:
    """The person the model `proposed` when `check` reads them in the turn of the quote
    `said`, at one of the quote's verbs, `I` reading as its speaker, keyed as the
    conversation's participant the quote names (`from_turn`); None otherwise."""
    if said is None:
        return None
    speaker = said.turn.speaker
    agreed = (_agreed(who, proposed, speaker) for who in check(said.text, speaker, said.span))
    name = next((n for n in agreed if n is not None), None)
    return None if name is None else from_turn(said.turn_map, said.turn, name)


def _stated_people(cand: dx.Candidate, loc: Located | None) -> People:
    """The people a conversation's candidate states, each `stated`: a decision maker or an
    owner only where its quote is in the document's text, said in one turn whose speaker
    is known, and a verb of the quote attributes the decision to
    (`attribution.explicit_makers`), or commits (`attribution.commitments`), the person the
    model named; a due date only beside such an owner, said in the owner's turn in the
    sentence of that owner's commitment (`_stated_due`). The model proposes; the quote
    decides."""
    decided = _turn_quote(cand.maker_evidence, loc) if cand.decision_maker else None
    owned = _turn_quote(cand.owner_evidence, loc) if cand.owner else None
    maker = _named(cand.decision_maker, decided, attribution.explicit_makers)
    owner = _named(cand.owner, owned, attribution.commitments)
    due, due_text = _stated_due(cand, loc, owned) if owner and owned else (None, "")
    return People(
        decision_maker=maker,
        decision_maker_basis="stated" if maker else None,
        owner=owner,
        owner_basis="stated" if owner else None,
        due=due,
        due_basis="stated" if due else None,
        due_text=due_text,
    )


def _assignee(item_type: str, loc: Located) -> PersonRef | None:
    """An issue thread's owner lead: the one assignee its head names, keyed as the
    thread's participant of that display name (`from_display_name`); None for any other
    document."""
    name = attribution.issue_assignee(loc.doc_text) if item_type == "issue_thread" else None
    return from_display_name(loc.turn_map, name) if name else None


def _people_of(source: ExtractSource, state: _Kept, key: str, record: Mapping[str, Any]) -> People:
    """The people the decision under `key` is recorded with: those this run's quotes
    state; a stated decision maker, or a stated owner and the due date it committed to,
    that they leave out, kept from `record`, the extractor's stored record of a decision
    this run restates ({} for any other), so a reply that omits one drops no one; and
    with no stated owner, the source's assignee as an owner lead (`field`) a person
    confirms or corrects, read from the issue as it is now. With no turn map read, which
    keys no one, the stored lead of the assignee's name keeps its keys, so a map read
    that failed rewrites no decision without them."""
    stored = read_people(record, writer_agent=EXTRACTOR_AGENT)
    people = state.people.get(key, People())
    if people.decision_maker is None and stored.decision_maker_basis == "stated":
        people = replace(
            people, decision_maker=stored.decision_maker, decision_maker_basis="stated"
        )
    if people.owner is None and stored.owner_basis == "stated":
        people = replace(people, owner=stored.owner, owner_basis="stated")
    # The owner by the same name, keyed since or not, keeps the date they committed to.
    same_owner = bool(people.owner and stored.owner and people.owner.name == stored.owner.name)
    if people.due is None and same_owner and stored.due_basis == "stated":
        people = replace(people, due=stored.due, due_basis="stated", due_text=stored.due_text)
    if people.owner is None and (lead := source.assignee) is not None:
        if (
            stored.owner_basis == "field"
            and stored.owner is not None
            and stored.owner.name == lead.name
            and source.located.turn_map is None
        ):
            lead = stored.owner
        people = replace(people, owner=lead, owner_basis="field")
    return people


async def _people_changed(people: People, record: dict[str, Any]) -> bool:
    """Whether the run records other people than the extractor's stored `record` keeps:
    never before every live server keeps them (none is stored until then), nor for a
    decision whose outcome is recorded, which a re-record would lose."""
    if svc.has_outcome(record) or people == read_people(record, writer_agent=EXTRACTOR_AGENT):
        return False
    return await decision_gates.people_ready()


async def _candidate(
    org: str,
    t: Target,
    source: ExtractSource,
    cand: dx.Candidate,
    section: str,
    texts: list[str],
    state: _Kept,
) -> tuple[DecisionRecordInput, RecordReport, bool]:
    """The candidate's record input, said at its said time, and its report line (action
    `written` under the input's key), with whether the code index answered for every name
    the candidate mentions."""
    files, signals, unresolved, complete = await resolve_mentions(
        org, t.code_namespace, cand, texts
    )
    # A path the document writes out (`src/Storages/MergeTreeData.cpp`) is a file too; the
    # explicit list turns off decision.record's own detection, so it is merged in here.
    files = [*files, *detect_value_files("\n".join(cand.quotes()))]
    if source.profile == "pr_description":
        # Only the PR's files, those the candidate names first.
        files = dx.pr_files_for(files, source.files, cand.quotes())
    inp = _record_input(org, t, source, cand, section, normalize_files(files))
    key = state.key_of(t, inp.category, inp.scenario)
    if window := t.window_tag_of(key):
        inp = inp.model_copy(update={"tags": [*inp.tags, window]})
    inp = _said(inp, key, cand, state)
    rec = RecordReport(
        key, "written", record_body(inp), signals, unresolved, quotes=tuple(cand.quotes())
    )
    return inp, rec, complete


async def _reconcile(
    org: str,
    t: Target,
    source: ExtractSource,
    cand: dx.Candidate,
    section: str,
    texts: list[str],
    dry_run: bool,
    *,
    still: bool | None,
    state: _Kept,
) -> RecordReport:
    """Decide what the candidate does to the target namespace, and do it unless `dry_run`.
    `still`: the support check's verdict on the key's stored row, when it is the
    extractor's on this document (None: not judged, and a frozen or acted-on row is then
    left as it is). The row is this document's when its lineage edge here names it."""
    from server.settings import settings

    inp, rec, complete = await _candidate(org, t, source, cand, section, texts, state)
    key = rec.memory_key
    hits = placing.CandidateHits(
        org,
        t.rows_namespace,
        inp,
        settings.memory_decision_extract_restatement_top_k,
        # A recorded rolling copy, or one its row marks; a worker-fed copy neither marks was
        # refused unless its source's window read as none (`_rolling_refusal`).
        rolling=state.rolling or marked(source.metadata),
    )
    names = cand.named_entities()
    # Every row the candidate writes carries the label of what it was read from.
    reads = placing.CandidateReads(source.label)
    placed = await _place(org, t, source, inp, key, section, texts, state, hits, reads, names)
    if placed is not None:
        rec = _placed_report(rec, placed)
        if placed.kind != "deferred":
            await _tag_placed(org, t, source, rec, label=reads.label)
        return rec
    writer = await live_writer_record(org, t.rows_namespace, key)
    if writer is not None:
        return await _reconcile_stored(
            org,
            t,
            source,
            cand,
            section,
            texts,
            dry_run,
            still=still,
            state=state,
            rec=rec,
            inp=inp,
            writer=writer,
            complete=complete,
            names=names,
            reads=reads,
        )
    left = await _left_unwritten(org, t, source, rec, inp, section, texts, state, hits, reads)
    if left is not None:
        return left
    if not dry_run:
        people = _people_of(source, state, key, {})
        sets_window = t.window_tag_of(key) is not None
        rec.memory_key = await _record_decision(
            inp,
            key,
            names,
            people,
            reads.label,
            t.scope,
            source.source_uri,
            sets_window=sets_window,
        )
        state.taken.add(rec.memory_key)
    return rec


async def _reconcile_stored(
    org: str,
    t: Target,
    source: ExtractSource,
    cand: dx.Candidate,
    section: str,
    texts: list[str],
    dry_run: bool,
    *,
    still: bool | None,
    state: _Kept,
    rec: RecordReport,
    inp: DecisionRecordInput,
    writer: Any,
    complete: bool,
    names: list[str],
    reads: placing.CandidateReads,
) -> RecordReport:
    """`_reconcile` for a candidate whose key holds a live decision, whose writer record is
    `writer`: the candidate `inp` (its files `complete` when the code index answered for
    every name, naming the entities `names`) is compared with the stored row and written
    over it, with the label of `reads`, unless `dry_run` or the run leaves the row."""
    key = rec.memory_key
    row = await get_by_key(
        Identity(
            org=org,
            namespace=t.rows_namespace,
            agent=writer.agent,
            user_id=writer.user_id,
            session_id=writer.session_id,
        ),
        key,
        scope=WHOLE_NAMESPACE,
        fresh=True,
        strong=True,
    )
    if row is None:
        # The live row behind the writer record was deleted between the two reads: a
        # race the next run settles.
        rec.race = "deleted"
        rec.action = "row_changed"
        return rec
    if not complete:
        # The code index did not answer for every name: keep the files the row has
        # rather than drop one an earlier run resolved.
        inp = inp.model_copy(update={"files": list(row.files)})
        rec.body["files"] = list(row.files)
    extractor = _is_extractor(writer.agent, writer.user_id, writer.session_id)
    # An edge here naming versions makes this document one source of a decision that
    # holds several: the run never revises it in place.
    a_source = extractor and _source_of_versions(row, state)
    ours = _on_this_document(row, state) and extractor and not a_source
    record = svc.parse_record_json(writer.record_json)
    same = ours and still is True
    if same:
        inp = _restated(rec, inp, record, row)
    # A stated person this run's reply leaves out is kept only while the run restates
    # the decision as stored: a changed one names only the people its quotes state.
    restated = same or (ours and still is None and _same_words(record, inp))
    people = _people_of(source, state, key, record if restated else {})
    frozen = _frozen_reason(row, record, state) if ours else ""
    # A row the run leaves as it is, whatever the document says now; one that lacks a
    # removal of the document's label stands whole.
    as_is = ours and (bool(frozen) or svc.has_outcome(record))
    if as_is and row.status != "rejected" and not placing.carries(row, source.removals):
        return _short_of_label(rec)
    # Our own row is revised for its files, source, constraint or repository tag, or a
    # removal its document now passes on, too: a document extracted before its code was
    # indexed gains its files on a later run, and a decision mined before every server
    # kept people, or restated in a thread that has since named its owner, gains them.
    stale_row = (
        ours
        and not frozen
        and (not _same_row(row, inp, reads.label) or await _people_changed(people, record))
    )
    stored = _in_stored_words(inp, record, row)

    async def compared(
        done: RecordReport, fixed: Sequence[str] | None = row.reach_removed
    ) -> RecordReport:
        # Once the run knows what it does to the decision: as `stored`, or as `inp`
        # when the run writes it (`_compare_again`). A row it leaves as it stands takes
        # no removal from the comparison (`fixed`, its own); one it writes takes them.
        return await _compare_again(
            org, t, source, done, stored, inp, section, texts, state, reads, fixed=fixed
        )

    if left := await _left_by_review(
        rec,
        row,
        t,
        state,
        stored,
        ours=ours,
        frozen=bool(frozen),
        dry_run=dry_run,
        label=reads.label,
    ):
        return await compared(left)
    # A row of this document the run would leave as it stands is compared before that
    # is settled, as it stands: a removal the comparison passes on revises it.
    first = (
        ours
        and not as_is
        and (
            (same and not stale_row)
            or (still is None and _left_unjudged(row, record, inp, reads.label, state=state))
        )
    )
    if first:
        rec.action = "unchanged"
        await compared(rec, None)
        stale_row = stale_row or not placing.carries(row, reads.removals)
    if a_source:
        done = await _a_source(
            rec,
            org,
            t,
            source,
            inp,
            row,
            record,
            writer,
            section,
            texts,
            state,
            still=still,
            dry_run=dry_run,
            names=names,
            label=reads.label,
        )
        return await compared(done)
    if same and not stale_row:
        done = await _unchanged(
            rec, row, t, dry_run=dry_run, frozen=bool(frozen), label=reads.label
        )
        return done if first else await compared(done)
    if ours and still is None:
        again = await _unjudged(rec, row, record, inp, t, reads.label, dry_run=dry_run, state=state)
        if again is None:
            return rec if first else await compared(rec)
        inp = again
    if frozen:
        return await _flag_frozen(rec, row, t, dry_run, frozen, label=reads.label)
    if not ours:
        return _not_ours(rec, writer, row)
    if svc.has_outcome(record):
        known = await _outcome_known(rec, row, t, dry_run=dry_run, same=same, label=reads.label)
        return await compared(known)
    rec.action = "revised"
    names = names or _kept_names(row, record, inp, cand, state.edges[key])
    if not first:
        await compared(rec, None)
    if not dry_run:
        # A row recorded again is the extractor's own on this document, in words the
        # document states, so it takes the document's class as a first run would and not
        # the class its row held: `decision.kept_class` is for text kept of another source.
        sets_window = t.window_tag_of(key) is not None
        await _record_decision(
            inp,
            key,
            names,
            people,
            reads.label,
            t.scope,
            source.source_uri,
            sets_window=sets_window,
        )
    return rec


def _placed_report(rec: RecordReport, placed: placing.Placed) -> RecordReport:
    """The candidate's report line once placed: the placement's kind as its action, under
    the key of the decision it went onto, and the label wait that deferred it."""
    rec.action = placed.kind
    rec.retry = placed.retry
    rec.label_wait = placed.label_wait
    rec.rederiving = placed.rederiving
    if wait := placed.label_wait:
        rec.note = f"could not label it yet ({wait}): {_LABEL_WAITS.get(wait, wait)}"
    elif placed.rederiving:
        rec.note = f"under {placed.key}: {_REDERIVING}, so a run after that places it"
    elif placed.key and placed.key != rec.memory_key:
        rec.note = f"under {placed.key}"
    rec.memory_key = placed.key or rec.memory_key
    return rec


async def _place(
    org: str,
    t: Target,
    source: ExtractSource,
    inp: DecisionRecordInput,
    key: str,
    section: str,
    texts: list[str],
    state: _Kept,
    hits: placing.CandidateHits,
    reads: placing.CandidateReads,
    names: list[str],
) -> placing.Placed | None:
    """The candidate, naming the entities `names`, placed among the extractor's decisions
    of its scope (`decision_lineage_write`), those of its `hits`, or None when it is new
    and the run writes it under `key` with the label of `reads`: for a source that places
    nothing (`state.classify` unset: a dry run, or a pull request's description) and for
    a key this document already holds an edge on, whose row the run reconciles."""
    if state.classify is None or key in state.cited:
        return None
    ctx = _place_context(org, t, source, section, texts, state, state.classify)
    quotes = state.quotes.get(key, ())
    people = _people_of(source, state, key, {})
    return await placing.place_candidate(
        ctx, inp, quotes, people, hits, reads, key=key, names=names
    )


async def _match_scope(
    org: str,
    t: Target,
    source: ExtractSource,
    inp: DecisionRecordInput,
    rec: RecordReport,
    section: str,
    texts: list[str],
    state: _Kept,
    reads: placing.CandidateReads,
    *,
    said_at: datetime | None = None,
    fixed_removals: Sequence[str] | None = None,
) -> str | None:
    """Keep under the key of `rec` the decision of another scope that the decision `inp`,
    said at `said_at` and labelled as `reads` says (`placing.scope_match`), states again or
    changes, for a run that places its candidates and has link scopes: the run joins the
    two once it wrote `inp` (`_assert_links`), and the decisions of the scopes it could not
    be shown, which the run asks their own mining to compare again (`state.asks`).
    `fixed_removals`: the removals of a stored row the run leaves as it is, None for one
    it writes. Why the comparison could not be made, for a mining of the same revision to
    make it (the link scopes unread, or the comparison's own deferral), else None. Unread
    link scopes defer only a candidate the comparison would be made for
    (`placing.compares_scopes`) whose label carries no removal: one that carries a removal
    is compared only where a link scope holds it. A label the decisions found there
    cannot take yet is the candidate's label wait (`rec.label_wait`), named in its note:
    the run sends no set of the key, so the next mining compares it again."""
    if state.link_scopes == ():
        return None
    ctx = _place_context(org, t, source, section, texts, state, state.classify)
    if not placing.compares_scopes(ctx):
        return None
    if state.link_scopes is None:
        return None if reads.removals else _SCOPES_UNREAD
    key = rec.memory_key
    quotes = state.quotes.get(key, ())
    compared = await placing.scope_match(
        ctx,
        key,
        inp,
        quotes,
        state.link_scopes,
        reads,
        said_at=said_at,
        fixed_removals=fixed_removals,
    )
    # A decision compared again at another scope's ask asks nothing in turn: the scopes it
    # cannot be shown asked their own when they were written, or saw it then.
    if compared.unseen and key not in source.compare_again:
        state.asks[key] = compared.unseen
    match = compared.match
    if isinstance(match, placing.LabelWait):
        rec.label_wait = match.reason
        _add_note(
            rec,
            f"its link to a decision of another scope waits ({match.reason}): "
            f"{_LABEL_WAITS.get(match.reason, match.reason)}",
        )
        return None
    if isinstance(match, placing.ScopeMatch):
        state.scope_links[key] = match
        return None
    return match


async def _left_unwritten(
    org: str,
    t: Target,
    source: ExtractSource,
    rec: RecordReport,
    inp: DecisionRecordInput,
    section: str,
    texts: list[str],
    state: _Kept,
    hits: placing.CandidateHits,
    reads: placing.CandidateReads,
) -> RecordReport | None:
    """The report of a new decision the run does not write, or None: a frozen decision
    under another key reads as it (printed, never written), or its comparison with the
    link scopes could not be made (`_match_scope`), which leaves it for a mining of the
    same revision, as a deferred placement is (`rec.retry`: '' for a lost call, which the
    call reports). One the run writes takes the label of `reads`, which the comparison
    joined."""
    key = rec.memory_key
    peer = await _frozen_restatement(org, t.rows_namespace, key, hits)
    if peer is not None:
        rec.action = "already_recorded"
        rec.note = f"already recorded by {peer.agent} under {peer.memory_key}"
        return rec
    retry = await _match_scope(org, t, source, inp, rec, section, texts, state, reads)
    if retry is None:
        return None
    rec.action = "deferred"
    rec.retry = retry
    rec.note = "its link scopes were not compared; a mining of this revision writes it"
    return rec


async def _compare_again(
    org: str,
    t: Target,
    source: ExtractSource,
    rec: RecordReport,
    stored: DecisionRecordInput,
    written: DecisionRecordInput,
    section: str,
    texts: list[str],
    state: _Kept,
    reads: placing.CandidateReads,
    *,
    fixed: Sequence[str] | None,
) -> RecordReport:
    """Compare this document's decision of `rec`, whose set holding its `decided_in` was
    never sent (mined before the links were kept, or its scope link was not sent) or that
    another link scope asked to compare again (`ExtractSource.compare_again`), with the
    link scopes again once the run knows what it does to it: left standing as it
    stands (`_AS_STORED`), as its active version `stored` reads, said when
    `state.unlinked` holds; revised or given a new current version (`_AS_WRITTEN`), as
    the run writes it (`written`), said when its quotes were. `fixed`: the removals of a
    row the run does not write after the comparison, which takes no other, so it is shown
    only the namespaces whose removals it carries; None for one the run then writes with
    the label of `reads`, which the comparison joins. One the run flags, defers or leaves
    to a person is not compared: its set is not sent either, so its mark stays for a run
    that leaves it standing, as another scope's ask does (`_asked_left`). A comparison
    made is kept in `state.compared`; one that could not be made holds its set back
    (`state.undecided`) and leaves the document for a mining of the same revision
    (`rec.retry`). Answers `rec`."""
    key = rec.memory_key
    said = (state.unlinked or {}).get(key)
    if said is None or rec.action not in _STANDING:
        return rec
    current, said_at = (stored, said) if rec.action in _AS_STORED else (written, None)
    retry = await _match_scope(
        org,
        t,
        source,
        current,
        rec,
        section,
        texts,
        state,
        reads,
        said_at=said_at,
        fixed_removals=fixed,
    )
    if retry is not None:
        rec.retry = retry
        state.undecided.add(key)
    elif not rec.label_wait:
        state.compared.add(key)
    return rec


def _place_context(
    org: str,
    t: Target,
    source: ExtractSource,
    section: str,
    texts: list[str],
    state: _Kept,
    classify: placing.Classify | None,
) -> placing.PlaceContext:
    loc = state.located
    return placing.PlaceContext(
        org=org,
        scope=t.scope,
        doc_namespace=t.doc_namespace,
        source_uri=source.source_uri,
        section=section,
        doc_revision=source.revision,
        doc_metadata=source.metadata,
        doc_user_id=source.owner,
        item_time=loc.item_time if loc else None,
        texts=texts,
        cited=state.cited,
        classify=classify,
        widened=loc is not None and loc.widened,
        turn_map=loc.turn_map if loc else None,
        check_flags=functools.partial(_placed_flags, org, t, loc),
        removals=source.removals,
        head=source.head,
    )


async def _placed_flags(
    org: str,
    t: Target,
    loc: Located | None,
    fields: Mapping[str, Any],
    quotes: tuple[Quote, ...],
) -> tuple[CheckFlag, ...]:
    """The check flags of an edge a placement writes, as a mined edge gets them
    (`_meeting_flags`): those of the record it supports (`fields`) and its `quotes`."""
    flags = await _meeting_flags(org, t, loc, {"": (dict(fields), quotes)})
    return flags.by_key.get("", ())


def _source_of_versions(row: MemoryRow, state: _Kept) -> bool:
    """This document's edge on the row names the versions it supports: it stated one of
    the decision's versions or restated it, and another document's placement onto the
    decision, or its own, named them (`decision_lineage_write._prepared`)."""
    edge = state.edges.get(row.memory_key)
    return _on_this_document(row, state) and edge is not None and bool(edge.record_ids)


async def _a_source(
    rec: RecordReport,
    org: str,
    t: Target,
    source: ExtractSource,
    inp: DecisionRecordInput,
    row: MemoryRow,
    record: dict[str, Any],
    writer: Any,
    section: str,
    texts: list[str],
    state: _Kept,
    *,
    still: bool | None,
    dry_run: bool,
    names: list[str],
    label: LabelSet | None,
) -> RecordReport:
    """A decision this document is one source of (`_source_of_versions`), never revised
    in place. Still stated, its edge is refreshed and the row gains the repository's tag
    and its window tag (`Target.window_tag_of`, `restated`), written with the candidate's
    `label` (`_set_tags`); its text and files stay its current version's. Not judged, it
    is left for a run that judges it (`deferred`), and so is a row short of one of the
    source's removals (`placing.carries`): the document's words reach no reader its label
    leaves out. Stated otherwise, the candidate is placed onto it as a change by said time
    (`placing.place_change`; none in a dry run), and the row takes the window tag of a
    recorded rolling copy's edge (`_tag_placed`). Once placed, the retire step still
    judges the row (`state.placed_onto`) and retires a version this document no longer
    supports. A change not placed (`deferred`: the placement deferred, or a dry run)
    leaves the row, its versions and this document's edge to the next run: the document
    still states the decision, so the retire step never deletes it."""
    key = row.memory_key
    rec.body.update(agent=writer.agent, user_id=writer.user_id, session_id=writer.session_id)
    if not placing.carries(row, source.removals):
        rec.action = "deferred"
        rec.note = (
            "this document is one of its sources, and the decision lacks a removal of the "
            "document's label, so its edge stands as it is"
        )
        return rec
    if still is True:
        # As an unchanged row: its body in the stored words its edge's check flags are
        # found in, those of the version the edge names, which the support check judged,
        # and its edge refreshed (`state.restating`). A `source-changed` tag stays:
        # another source's change may have set it.
        stated = {**record, **state.stated.get(key, {})}
        rec.body = record_body(_in_stored_words(inp, stated, row))
        rec.action = "restated"
        rec.note = "this document is one of its sources and still states it"
        state.restating.add(key)
        await _reconcile_tags(
            rec, row, dry_run, t.row_tag, label=label, clears=False, window=t.window_tag_of(key)
        )
        return rec
    if still is None:
        rec.action = "deferred"
        rec.note = (
            "this document is one of its sources; the support check gave no verdict on what "
            "it stated, so its edge stands until a run judges it"
        )
        return rec
    rec.note = "this document is one of its sources and now states it otherwise"
    if dry_run:
        rec.action = "deferred"
        rec.note += "; a run that writes places the change by said time"
        return rec
    ctx = _place_context(org, t, source, section, texts, state, None)
    placed = await placing.place_change(
        ctx, row, inp, state.quotes.get(key, ()), _people_of(source, state, key, {}), names=names
    )
    rec.action = placed.kind
    rec.retry = placed.retry
    rec.rederiving = placed.rederiving
    if placed.rederiving:
        rec.note += f"; {_REDERIVING}, so its edge stands until a run after that places it"
    elif placed.kind == "deferred":
        rec.note += "; its placement was deferred, so its edge stands until a run places it"
    else:
        state.placed_onto.add(key)
        await _tag_placed(org, t, source, rec, label=label)
    return rec


async def _lineage_call(report: ExtractReport, system: str, user: str, section: str) -> str | None:
    """The placement's model call (`decision_lineage_write`), billed as a support check;
    None when it is lost (`_call`, which reports it under the candidate's `section`),
    which leaves the candidate for the next run. A hold on the org's calls goes up: it
    stops the run's writes, and the run retires nothing."""
    from server.llm.client import get_llm_client

    with cost_accumulator.watch_costs() as watch:
        got = await _call(
            get_llm_client(),
            system,
            user,
            section,
            report,
            cap=llm_max_tokens("decision_support"),
            stage="decision_support",
            deadline=None,
        )
    report.lineage_usd += watch.cost_usd
    report.lineage_calls += watch.llm_calls
    if got is None and report.held is not None:
        raise report.held
    return None if got is None else got[0]


def _kept_names(
    row: MemoryRow,
    record: dict[str, Any],
    inp: DecisionRecordInput,
    cand: dx.Candidate,
    edge: LineageEdge,
) -> list[str]:
    """The row's names that a re-record whose read named none keeps (`svc.kept_names`):
    each one except those the stored edge's quotes or the stored record wrote and the new
    quotes and record no longer write. memory.set keeps a head's entities over the same
    text, so a name is dropped here or not at all; with none left it keeps them all."""
    before = [*(q.text for q in edge.quotes), *svc.label_fields(record)]
    after = [*cand.naming_quotes(), *svc.label_fields(record_body(inp))]
    return svc.kept_names(row.entities, before, after)


async def _record_decision(
    inp: DecisionRecordInput,
    key: str,
    entities: list[str],
    people: People,
    label: LabelSet | None,
    scope: Scope,
    source_uri: str,
    *,
    sets_window: bool = False,
) -> str:
    """decision.record of `inp` under `key` with the `entities` its quotes name, the
    `people` the run checked and the label derived from its source, then its audit row,
    which carries the label of the memory row the write stored (`on_row`): the derived label
    joined with what a row it wrote over carries; a per-item decision with its `scope`'s
    list origin and the item at `source_uri` it was mined from, which a decision recorded
    again keeps as stored. Answers the key it was recorded under: a new decision whose key
    the collection's other store holds takes a disambiguated one, where a decision of its
    scope recorded so is revised (`decision_scope_keys.recorded_key`). A decision whose
    publication is pending under Postgres is committed with its record, edges and
    supersedes, so it is audited as written. Its reserved window tag is written as
    `inp.tags` holds it when `sets_window`, else kept as stored."""
    from server.memory.app.decision import handle_decision_record

    # decision.record takes no precondition: a decision.outcome that lands between the run's
    # read and this write is replaced by the new record, outcome and all. The extractor's
    # decision answers no question, whichever transport runs the pass, and names only the
    # people its quotes state: never the extractor as its maker.
    stored: list[Mapping[str, Any]] = []
    try:
        with _window_writer(sets_window):
            out = await handle_decision_record(
                inp,
                provenance=DecisionProvenance(),
                entities=entities,
                people=people,
                label=label,
                key=key,
                scope=scope,
                origin_item=source_uri if scope.per_item else "",
                on_row=stored.append,
            )
        key = out.memory_key
    except PublicationPending as e:
        key = str(e.extra.get("memory_key") or key)
        log.warning("decisions extract: %s is written; its publication is pending", key)
    await _audit("decision.record", inp, [audit_label.label_of(r) for r in stored])
    return key


def _window_writer(sets_window: bool) -> contextlib.AbstractContextManager[None]:
    """The extractor's write of a row's window tag (`WINDOW_TAG`), reserved to it."""
    return state_writer((WINDOW_TAG,)) if sets_window else contextlib.nullcontext()


def _restated(
    rec: RecordReport, inp: DecisionRecordInput, record: dict[str, Any], row: MemoryRow
) -> DecisionRecordInput:
    """The input of the extractor's own row the document still states, in its stored
    words; `rec` carries that body, and a note when the document reads another stage."""
    read_as = inp.stage
    inp = _in_stored_words(inp, record, row)
    rec.body = record_body(inp)
    if read_as != inp.stage and not svc.has_outcome(record):
        rec.note = f"the document reads as {read_as}; the row keeps its stage {inp.stage}"
    return inp


async def _unjudged(
    rec: RecordReport,
    row: MemoryRow,
    record: dict[str, Any],
    inp: DecisionRecordInput,
    t: Target,
    label: LabelSet | None,
    *,
    dry_run: bool,
    state: _Kept,
) -> DecisionRecordInput | None:
    """The extractor's row the support check gave no verdict on: None when it is left as
    it is (`rec` unchanged, its body in the stored words, linked to the repository as the
    retire step links a row it keeps, the tags written with the candidate's `label`), else
    the input to record again, in the stored words when only the row's fields changed.
    Either way its `source-changed` tag stays: no verdict clears nothing."""
    if _left_unjudged(row, record, inp, label, state=state):
        rec.action = "unchanged"
        _add_note(rec, "the support check gave no verdict on the row; left as it is")
        rec.body = record_body(_in_stored_words(inp, record, row))
        window = t.window_tag_of(row.memory_key)
        await _reconcile_tags(
            rec, row, dry_run, t.row_tag, label=label, clears=False, window=window
        )
        return None
    if _same_words(record, inp):
        inp = _in_stored_words(inp, record, row)
    if SOURCE_CHANGED_TAG in row.tags:
        inp = inp.model_copy(update={"tags": [*inp.tags, SOURCE_CHANGED_TAG]})
    rec.body = record_body(inp)
    return inp


def _left_unjudged(
    row: MemoryRow,
    record: dict[str, Any],
    inp: DecisionRecordInput,
    label: LabelSet | None,
    *,
    state: _Kept,
) -> bool:
    """A row the support check gave no verdict on stays as it is when it is frozen or acted
    on (flagged only on a verdict), or when the read words it as stored and it carries the
    removals of `label`."""
    if _frozen(row, record, state) or svc.has_outcome(record):
        return True
    return _same_words(record, inp) and _same_row(row, inp, label)


def _add_note(rec: RecordReport, note: str) -> None:
    """Add `note`, when there is one, to the report line's note, after the one it holds."""
    if note:
        rec.note = f"{rec.note}; {note}" if rec.note else note


def _short_of_label(rec: RecordReport) -> RecordReport:
    """The extractor's own row on this document that the run leaves as it is (frozen, or
    holding an outcome) and that lacks a removal of the document's label: left whole, its
    edge included (`deferred`), so the document's newer words reach no reader the label
    leaves out."""
    rec.action = "deferred"
    rec.note = (
        "a person or its recorded outcome keeps it as it is, and it lacks a removal of the "
        "document's label, so it and its edge stand as they are"
    )
    return rec


def _not_ours(rec: RecordReport, writer: Any, row: MemoryRow) -> RecordReport:
    """Another writer's record or another document's row under the key: printed, never
    written."""
    rec.body.update(agent=writer.agent, user_id=writer.user_id, session_id=writer.session_id)
    rec.action = "not_ours"
    rec.note = (
        f"recorded by {writer.agent} from {row.source_resource_id or 'no document'}; "
        "the extractor revises only its own rows on this document"
    )
    return rec


async def _outcome_known(
    rec: RecordReport,
    row: MemoryRow,
    t: Target,
    *,
    dry_run: bool,
    same: bool,
    label: LabelSet | None,
) -> RecordReport:
    """The extractor's own row on this document whose outcome is recorded: never recorded
    again, since decision.record rebuilds the record from the body and would drop the
    outcome. Its tags are reconciled when the document says what it says again (`same`),
    and it is flagged otherwise, with the candidate's `label`. A note the line holds (a
    link-scope wait) stays first."""
    _add_note(rec, "its outcome is recorded; re-recording would lose it")
    rec.action = "outcome_known" if same else await _flag(rec, row, dry_run, t.row_tag, label=label)
    if same:
        # Only its row fields are stale.
        await _reconcile_tags(rec, row, dry_run, t.row_tag, label=label)
    return rec


async def _unchanged(
    rec: RecordReport,
    row: MemoryRow,
    t: Target,
    *,
    dry_run: bool,
    frozen: bool,
    label: LabelSet | None,
) -> RecordReport:
    """The extractor's own row on this document, still stated: nothing is written but
    tags, with the candidate's `label`. A row that is not frozen reached here with its
    repository and constraint tags the same already; only a `source-changed` tag can still
    be cleared, and its window tag set (`Target.window_tag_of`)."""
    rec.action = "unchanged"
    window = t.window_tag_of(row.memory_key)
    await _reconcile_tags(
        rec, row, dry_run, t.row_tag if frozen else "", label=label, window=window
    )
    return rec


async def _left_by_review(
    rec: RecordReport,
    row: MemoryRow,
    t: Target,
    state: _Kept,
    stored: DecisionRecordInput,
    *,
    ours: bool,
    frozen: bool,
    dry_run: bool,
    label: LabelSet | None,
) -> RecordReport | None:
    """The report of a row people's reviews keep from the run, or None: a rejected row (a
    person's Contract, which a re-mine never revives); the extractor's own row whose
    current text a person's correction wrote (no source change: it keeps its text and
    loses a `source-changed` tag, written with the candidate's `label`); and a frozen own
    row whose review records were not read, left as it is, its body `stored`, the input in
    the row's words."""
    mid = str(row.memory_id)
    if row.status == "rejected":
        rec.action = "rejected"
        rec.note = "a person marked it wrong; the extractor leaves it"
    elif ours and mid in state.reviews.corrected:
        rec.body.update(agent=row.agent, user_id=row.user_id, session_id=row.session_id)
        rec.action = "reviewer_corrected"
        rec.note = "a person corrected it in review; the document's wording does not change it"
        await _reconcile_tags(rec, row, dry_run, t.row_tag, label=label)
    elif ours and frozen and mid in state.reviews.unread:
        rec.action = "unchanged"
        rec.note = "its review records could not be read; left as it is"
        rec.body = record_body(stored)
    else:
        return None
    return rec


# What a frozen row's report line says, by why it is frozen: the frozen row is kept, and
# the new body is printed for a person to send.
_FROZEN_NOTES = {
    "pinned": "pinned; the document now says otherwise; to accept this body, unpin the row "
    "with memory.unpin, then send it",
    "attested": "attested; the document now says otherwise; to accept this body, send it "
    "and attest the new decision again with memory.verify",
    "edited": "edited since it was extracted; the document now says otherwise; to accept "
    "this body, send it",
    "restored": "restored by a person after its document was removed; the document now says "
    "otherwise; to accept this body, send it",
    "unknown": "who wrote its current text could not be read, so it is kept; to accept "
    "this body, send it",
}


async def _flag_frozen(
    rec: RecordReport,
    row: MemoryRow,
    t: Target,
    dry_run: bool,
    reason: str,
    *,
    label: LabelSet | None,
) -> RecordReport:
    """A frozen row of this document (`reason`, from `_frozen_reason`) the document now
    contradicts: flagged with the candidate's `label`, and the new body printed in the
    run's report under the row's identity (a pinned writer row refuses decision.record). A
    note the line holds (a link-scope wait) stays first."""
    rec.body.update(agent=row.agent, user_id=row.user_id, session_id=row.session_id)
    _add_note(rec, _FROZEN_NOTES[reason])
    rec.action = await _flag(rec, row, dry_run, t.row_tag, label=label)
    return rec


async def _frozen_restatement(
    org: str, namespace: str, key: str, hits: placing.CandidateHits
) -> MemoryRow | None:
    """A frozen decision row (pinned or attested) under another key that reads as this
    decision: of the candidate's decision `hits` at or above the namespace's conflict
    threshold, a cosine as their similarity is, the most similar one with a frozen row
    among the first `hits.top_k` keys. The rows are the candidate's peers, judged as the
    run judges them (`label_scope.judging_peers`): under `label_scope.peers_judged_as`
    only those every reader of the namespace reads, so a frozen row that carries a removal
    entry whose rule lapsed keeps no candidate unwritten, and a key whose rows are all
    such rows takes none of the `top_k` places."""
    from server.memory.app.conflicts import resolve_conflict_floor
    from server.memory.app.search.scoring import one_per_key

    threshold, _ = await resolve_conflict_floor(org, namespace, "decision")
    close = [h for h in await hits.rows() if h.memory_key != key and h.similarity >= threshold]
    close.sort(key=lambda h: h.similarity, reverse=True)
    taken = 0
    # _rows_of_key reads every row of a key: read each key once, at its most similar hit
    for hit in one_per_key(close, namespace):
        if taken >= hits.top_k:
            break
        # Every identity's row of the key, read exactly: a frozen one may sit beside a
        # newer one that is not.
        rows = await _rows_of_key(org, namespace, hit.memory_key)
        with label_scope.judging_peers():
            kept = await label_scope.kept_rows(org, namespace, rows)
        if rows and not kept:
            continue
        taken += 1
        for row in kept:
            if row.memory_type == "decision" and _confirmed(row):
                return row
    return None


async def _rows_of_key(org: str, namespace: str, key: str) -> list[MemoryRow]:
    """The live rows of `key` under every identity: who holds it, then those rows whole.
    A row with no recorded actor (written before rows carried one) is not listed."""
    holders = await actors_by_key(org, [(namespace, key)], scope=WHOLE_NAMESPACE)
    idents = [
        (org, namespace, h["agent"], h["user_id"], h["session_id"], key)
        for h in holders.get((namespace, key), [])
    ]
    return list((await memory_rows_by_identity_keys(idents)).values())


async def resolve_mentions(
    org: str, namespace: str, cand: dx.Candidate, texts: list[str]
) -> tuple[list[str], list[str], list[str], bool]:
    """(files, signal lines, unresolved names, complete): each code name the document text
    holds, looked up with code.symbol; a name with exactly one defining file adds that file,
    unless the file is a test or a Markdown page. `complete` is False when a lookup could not
    read the index."""
    mentions = dx.sort_mentions(cand.mentions, "\n".join(texts))
    files: list[str] = []
    signals: list[str] = []
    complete = True
    unresolved = [f"{name} ({kind})" for name, kind in mentions.unresolved]
    for name, signal in mentions.symbols:
        definitions = await symbol_definitions(org, namespace, name)
        path = dx.definition_path(definitions or [])
        if definitions is None:
            complete = False
            signals.append(f"{name}: {signal}, unknown (code index unavailable)")
        elif definitions and not any(dx.governs(p) for p, _ in definitions):
            line = f"{name}: {signal}, only a test or a page defines it"
            if not dx.looks_like_setting(name):
                # A test or a page names code the index does not show: a human adds the file.
                unresolved.append(f"{name} (only tests or pages)")
            elif any(is_markdown_path(p) for p, _ in definitions):
                # A page writes about a setting (a test fixture may share its name).
                unresolved.append(f"{name} (setting)")
                line += "; reported as a setting"
            # else: a snake_case name only tests define is a helper.
            signals.append(line)
        elif path and dx.governs(path):
            signals.append(f"{name}: {signal}, exact -> {path}")
            if path not in files:
                files.append(path)
        elif definitions:
            # Defined in several files: code all the same, for a human to pick the file.
            unresolved.append(f"{name} (several definitions)")
            signals.append(f"{name}: {signal}, no single definition")
        elif dx.looks_like_setting(name):
            # A backticked snake_case name the index does not define: likely a setting.
            unresolved.append(f"{name} (setting)")
            signals.append(f"{name}: {signal}, no definition; reported as a setting")
        else:
            signals.append(f"{name}: {signal}, no definition")
    return files, signals, unresolved, complete


async def symbol_definitions(org: str, namespace: str, name: str) -> list[tuple[str, str]] | None:
    """The (path, qualified name) definitions of `name` in the namespace's code index,
    [] when none, None when the index could not be read."""
    from server.code.api.models_symbol import CodeSymbolInput
    from server.code.app.symbol import handle_code_symbol

    try:
        out = await handle_code_symbol(
            CodeSymbolInput(
                org=org,
                namespace=namespace,
                name=name,
                include_body=False,
                include_history=False,
                include_examples=False,
                include_lessons=False,
                lead=False,
                consumer=EXTRACTOR_AGENT,
            )
        )
    except Exception as e:  # noqa: BLE001 — a lookup failure leaves the file out, never the record
        log.warning("decisions extract: code.symbol %s failed: %s", name, e)
        return None
    return [(u.path, u.symbol) for u in out.definitions]


def _tags_for(
    row: MemoryRow, *, source_changed: bool, repo_tag: str, window: str | None = None
) -> list[str]:
    """The row's tags with `source-changed` set or dropped, `repo_tag` added when the row
    carries no `repo:` tag yet, and `window` (`Target.window_tag_of`) in place of its
    window tag: '' drops it, None leaves it."""
    tags = [t for t in row.tags if t != SOURCE_CHANGED_TAG]
    if repo_tag and not any(t.startswith("repo:") for t in tags):
        tags.append(repo_tag)
    if window is not None:
        tags = [*(t for t in tags if not t.startswith(WINDOW_TAG)), *([window] if window else [])]
    return [*tags, SOURCE_CHANGED_TAG] if source_changed else tags


def _tag_note(row: MemoryRow, tags: list[str], dry_run: bool) -> str:
    """What a tag write on a kept row does, for its report line."""
    notes = []
    if SOURCE_CHANGED_TAG in row.tags and SOURCE_CHANGED_TAG not in tags:
        notes.append("would clear source-changed" if dry_run else "source-changed cleared")
    for tag in tags:
        if tag.startswith(("repo:", WINDOW_TAG)) and tag not in row.tags:
            notes.append(f"would tag {tag}" if dry_run else f"tagged {tag}")
    for tag in row.tags:
        if tag.startswith(WINDOW_TAG) and tag not in tags:
            notes.append(f"would drop {tag}" if dry_run else f"dropped {tag}")
    return "; ".join(notes)


async def _reconcile_tags(
    rec: RecordReport,
    row: MemoryRow,
    dry_run: bool,
    repo_tag: str,
    *,
    label: LabelSet | None,
    clears: bool = True,
    window: str | None = None,
) -> None:
    """On a row the document still states: drop its `source-changed` tag, add the
    repository's tag and set its `window` tag (`_tags_for`), the write carrying `label`
    (`_set_tags`). A row the run does not record again gets the tags this way, so the
    pre-edit block serves it too. One that `clears` no flag (not judged, or one of several
    sources) keeps its `source-changed` tag."""
    flag = not clears and SOURCE_CHANGED_TAG in row.tags
    tags = _tags_for(row, source_changed=flag, repo_tag=repo_tag, window=window)
    if set(tags) == set(row.tags):
        return
    sets_window = window is not None
    if not dry_run and (moved := await _set_tags(row, tags, label=label, sets_window=sets_window)):
        rec.race = moved  # reported once, in `races`
        return
    _add_note(rec, _tag_note(row, tags, dry_run))


async def _flag(
    rec: RecordReport, row: MemoryRow, dry_run: bool, repo_tag: str, *, label: LabelSet | None
) -> Action:
    """Tag a row the document now contradicts `source-changed`, and add the repository's
    tag, the write carrying `label` (`_set_tags`); the action it reports."""
    tags = _tags_for(row, source_changed=True, repo_tag=repo_tag)
    if set(tags) == set(row.tags):
        return "already_flagged"
    if not dry_run and (moved := await _set_tags(row, tags, label=label)):
        rec.race = moved
        return "row_changed"
    _add_note(rec, _tag_note(row, tags, dry_run))
    # The tag was there already when only the repository's tag was missing.
    return "already_flagged" if SOURCE_CHANGED_TAG in row.tags else "flagged"


async def _set_tags(
    row: MemoryRow, tags: list[str], *, label: LabelSet | None, sets_window: bool = False
) -> str:
    """Write a row's tags, tags only, so the pin and the value stay: '' when written,
    "deleted" or "rewritten" when the row was deleted or rewritten since the run read it (a
    race). The write is a new version by the extractor: the row's actor and age move to
    it. By its memory_id: memory.update reads a `-` user or session as any, so a key two
    identities hold would be ambiguous there. In the row's own namespace: a namespace
    restored from it holds the id and the same value, which the hash would match. Its
    key and writer also stay fixed because a restore can reuse an id in one namespace. Its
    reserved window tag is written as `tags` holds it when `sets_window`, else kept.

    The tags are drawn from the mined document, so the write carries `label`, the label
    derived from it (`ExtractSource.label`, a candidate's `CandidateReads.label`), as the
    run's decision.record of the row does: the revision path joins it with the row's
    label, which only narrows who reads the row, and refuses one the row cannot carry where
    it is (`write.revised_label`), raising with nothing written. None, a document that
    drops nothing, leaves the row's label as it is; no read of the request it runs in
    labels it."""
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app.update import handle_memory_update_by_id
    from server.memory.app.write import served_sha256

    body = MemoryUpdateByIdInput(
        org=row.org,
        memory_id=row.memory_id,
        tags=tags,
        char_limit=row.char_limit,  # None would drop the row's cap
        if_match_sha256=served_sha256(row),
    )
    body._label = label
    # Conditional on the value read, so a value changed since is not tagged from the old one;
    # the hash covers the value only, so a tags-only edit since the read is overwritten.
    try:
        with _window_writer(sets_window):
            out = await handle_memory_update_by_id(
                body,
                in_namespace=row.namespace,
                at_key=(row.agent, row.user_id, row.session_id, row.memory_key),
            )
    except HTTPException as e:
        # A hash mismatch carries the live hash; a busy key's refusal does not.
        if isinstance(e.detail, dict) and "current_sha256" in e.detail:
            return "rewritten"
        raise
    return "" if out.updated else "deleted"


async def _audit(op_name: str, inp: Any, entries: Sequence[Mapping[str, Any] | None]) -> None:
    """The audit row the transport writes after a successful call of an op declaring
    `audit` with no `audit_subject` (decision.record, memory.delete_version), written here
    since an in-process call has no transport: the op's name, the writer actor
    (`process:cli:decisions`) and the input as `audit.input_subject` shapes it, its text
    as lengths; the row keeps no document citation, as the transport's
    (`audit_label.stored_subject`). Best effort, as there. It carries `entries`, the label
    entries of the decision it names (`audit_label.with_labels`), beside the ones the
    write noted: a run outside any request or worker pass notes nothing, and a mined
    decision carries the removal entries of its documents."""
    from server.memory.app.provenance import writer_actor
    from server.observability import audit

    subject = audit.input_subject(inp)
    await audit.emit(
        op_name,
        org=inp.org,
        namespace=inp.namespace,
        actor=writer_actor("-"),
        subject=audit_label.with_labels(inp.org, inp.namespace, subject, entries),
    )


async def _retire(
    report: ExtractReport,
    own: list[tuple[MemoryRow, dict[str, Any]]],
    state: _Kept,
    written: set[str],
    repo_tag: str,
    may_write: Callable[[], bool] | None,
    writes: TaskSet,
    *,
    label: LabelSet | None,
) -> None:
    """Contract the extractor's own rows on this document that the support check found no
    longer stated: delete one that is not frozen; tag a frozen one (`_frozen_reason`), or
    one with a recorded outcome, `source-changed`. An unfrozen one that this run
    recorded under another key (its heir) is deleted too, so the decision is not served
    twice. A row still stated stays, even when this run's model did not emit it again,
    and so does a row the check gave no verdict on. The step never drops a
    `source-changed` tag; reconcile drops it when the row is still stated again. A row it
    keeps gains `repo_tag`, as a row reconcile keeps does. Its tags are written with
    `label`, the label derived from the document (`_set_tags`), since the step writes for
    no candidate."""
    for row, record in own:
        if row.memory_key in written:
            continue
        if not _may_go_on(report, may_write):
            return
        try:
            await _whole(
                writes, _retire_one(report, row, record, repo_tag, state=state, label=label)
            )
        except _REPORTED_ERRORS as e:
            report.refused.append(f"{row.memory_key}: {_refusal(e)}")


async def _retire_one(
    report: ExtractReport,
    row: MemoryRow,
    record: dict[str, Any],
    repo_tag: str,
    *,
    state: _Kept,
    label: LabelSet | None,
) -> None:
    """The retire step for one of the extractor's rows and its own record, its tags
    written with `label`; its writes raise to the caller, which reports them."""
    key = row.memory_key
    still = state.still.get(key)
    heir = state.heirs.get(key, "")
    mid = str(row.memory_id)
    # A rejected row is a person's Contract and a corrected one a person's Revise: the
    # document's wording changes neither; nor a frozen row whose reviews were not read.
    if row.status == "rejected" or mid in state.reviews.corrected:
        return
    if mid in state.reviews.unread and _frozen(row, record, state):
        return
    if still is False:
        await _retire_gone(report, row, record, repo_tag, state=state, heir=heir, label=label)
    elif repo_tag:
        # Still stated, or not judged, though the model did not emit it: it stays, linked.
        flagged = SOURCE_CHANGED_TAG in row.tags
        await _retire_tags(report, row, flagged, repo_tag, label=label)


async def _retire_gone(
    report: ExtractReport,
    row: MemoryRow,
    record: dict[str, Any],
    repo_tag: str,
    *,
    state: _Kept,
    heir: str,
    label: LabelSet | None,
) -> None:
    """One of the extractor's rows this document no longer states, under the decision's
    review lease (none in a dry run, which writes nothing): the edges written for the row
    and its held versions are read again, since the run's lineage holds only this
    document's edges. When this run placed what the document now states onto the decision
    (`state.placed_onto`), its edge supports that and stays, and each version no live or
    kept edge supports any more is retired (`_retire_versions`). While another document's
    live or kept edge supports a held version, the versions only this document's edge
    supported are retired first and its edge dropped last, so a run after a failed retire
    finds the edge again, the drop applied before the lease is let go: the decision
    stays. With none, the row goes as it always did:
    deleted when not frozen and with no outcome, under its heir's key when this run wrote
    one (replaced), else tagged `source-changed`. A delete drops every live edge read
    here first (`_delete_row`), another document's naming a proposal included.

    A row resting on a rolling copy keeps a mark the cascade purges it by, early rather
    than when the copy's range comes due (`_stamp_window`): a delete writes its live edges
    `retired` in place of dropping them (`_on_window`, `_let_go`), and a run on such a copy
    retires no version of a decision another document supports, since a retired version's
    record would keep the copy's text where no edge leads, but stamps its edge here, so the
    cascade purges, version by version, what rested on the copy. That holds for a decision
    it placed a change onto too, once a version the copy's edge named before the run is
    left with no source: the copy's edge is the one mark of its address, so the change it
    now states goes with it, and its next mining places that change again."""
    from server.memory.app.decision_review import review_lease

    key = row.memory_key
    window = _on_window(row, state)
    edge = state.edges.get(key)
    lease = (
        contextlib.nullcontext() if report.dry_run else review_lease(row.org, str(row.memory_id))
    )
    async with lease:
        edges = await decision_current.key_edges(
            row.org, decision_lineage.memory_key_of(row), row.memory_id
        )
        supporting = [e for e in edges if e.state in SUPPORTING_STATES]
        here = next((e for e in edges if edge is not None and e.address == edge.address), None)
        mine = [here] if here is not None else []
        if key in state.placed_onto:
            held = await decision_current.held_versions(row.org, row.namespace, key)
            stated = edge.record_ids if edge is not None else ()
            if state.rolling and any(r.record_id in stated for r in _unsupported(held, supporting)):
                await _stamp_window(row, mine)
                report.retired_sources.append(key)
                return
            await _retire_versions(
                report, row, record, held, supporting, edges, repo_tag, state=state, label=label
            )
            return
        others = [e for e in supporting if e is not here]
        held = await decision_current.held_versions(row.org, row.namespace, key) if others else []
        active = next((r.record_id for r in held if r.status == "active"), None)
        if any(
            decision_versions.supports(e, r.record_id, active_id=active)
            for e in others
            for r in held
        ):
            if state.rolling and not report.dry_run:
                await _stamp_window(row, mine)
            elif not report.dry_run:
                if not await _retire_versions(
                    report, row, record, held, others, edges, repo_tag, state=state, label=label
                ):
                    return
                if here is not None and here.state != "deleted":
                    # Applied before the lease is let go: the next run on the decision
                    # reads its other sources, and a dropped edge it still found there
                    # would let it drop its own edge too and leave the decision unsourced.
                    await decision_sources.drop_edges(row.org, [here], wait=True)
            report.retired_sources.append(key)
            return
        # Replaced: no longer stated, and this run wrote the decision under another key in
        # its place. A row with a recorded outcome is kept: deleting it would lose the
        # outcome, and so is one a person stands behind, a person's restore its own edges
        # mark included, which the cascade's next pass keeps on them (R8).
        keep = (
            _frozen(row, record, state)
            or svc.has_outcome(record)
            or decision_lineage.restore_marked_by(row, edges)
        )
        if heir in state.recorded and not keep:
            if await _delete_row(report, row, edges, window=window):
                report.replaced.append(f"{key} -> {heir}")
            return
        await _retire_row(
            report, row, edges, keep=keep, repo_tag=repo_tag, window=window, label=label
        )


def _on_window(row: MemoryRow, state: _Kept) -> bool:
    """Whether the retire step writes the edges of `row` it lets go of `retired` rather
    than drop them (`_let_go`): the run mines a recorded rolling copy, or the row's window
    tag says its text rests on one."""
    return state.rolling or windowed(row.tags)


async def _retire_versions(
    report: ExtractReport,
    row: MemoryRow,
    record: dict[str, Any],
    held: Sequence[KindRecord],
    sources: Sequence[LineageEdge],
    edges: Sequence[LineageEdge],
    repo_tag: str,
    *,
    state: _Kept,
    label: LabelSet | None,
) -> bool:
    """Retire each of the decision's `held` versions that none of `sources`, its live or
    kept sources left, supports and no person stood behind (`decision_current`, which
    makes the version said latest current and re-tiles the rest), and tag the row
    `source-changed` when such a version stays because one did. With no version left the
    row is deleted, every live edge of `edges` (the decision's own, read under its lease)
    let go of first (`_on_window`). The versions are settled even with none to retire, so
    a row an earlier settle's row write left stating a retired version states the current
    one again; a row a person or a process stands behind keeps its text. Whether the row
    stays."""
    active = next((r.record_id for r in held if r.status == "active"), None)
    frozen = _frozen(row, record, state)
    unsupported = _unsupported(held, sources)
    kept = [
        r
        for r in unsupported
        if (r.record_id == active and frozen)
        or svc.has_outcome(svc.parse_record_json(r.record_json))
    ]
    if kept:
        await _retire_tags(report, row, True, repo_tag, label=label)
    retire = [r.record_id for r in unsupported if r not in kept]
    if not held or (frozen and not retire):
        return True
    current = await decision_current.retire_versions(
        row.org, row.namespace, row.memory_key, retire, move_row=not frozen, row=row
    )
    if current is None:
        window = _on_window(row, state)
        await _retire_row(
            report, row, edges, keep=False, repo_tag=repo_tag, window=window, label=label
        )
        return False
    return True


def _unsupported(held: Sequence[KindRecord], sources: Sequence[LineageEdge]) -> list[KindRecord]:
    """The versions of `held` that none of `sources` supports."""
    active = next((r.record_id for r in held if r.status == "active"), None)
    return [
        r
        for r in held
        if not any(decision_versions.supports(e, r.record_id, active_id=active) for e in sources)
    ]


async def _retire_row(
    report: ExtractReport,
    row: MemoryRow,
    edges: Sequence[LineageEdge],
    *,
    keep: bool,
    repo_tag: str,
    label: LabelSet | None,
    window: bool = False,
) -> None:
    """Delete the extractor's row by its writer, its live `edges` let go of first
    (`_delete_row`, `window`), or tag it `source-changed` (and `repo_tag`) with `label`
    when it is to be kept. Reported only once written: a refused write is reported as
    refused instead."""
    if not keep:
        if await _delete_row(report, row, edges, window=window):
            report.retired.append(row.memory_key)
        return
    await _retire_tags(report, row, True, repo_tag, label=label)


async def _retire_tags(
    report: ExtractReport,
    row: MemoryRow,
    source_changed: bool,
    repo_tag: str,
    *,
    label: LabelSet | None,
) -> None:
    """Set the tags of a row the retire step keeps (`_tags_for`), if they change, with
    `label` (`_set_tags`). Once written, its key is reported in `flagged` when it gained
    `source-changed` and in `linked` when it gained a repository's tag; a write that lost a
    race, in `races`."""
    tags = _tags_for(row, source_changed=source_changed, repo_tag=repo_tag)
    if set(tags) == set(row.tags):
        return
    if not report.dry_run and (moved := await _set_tags(row, tags, label=label)):
        report.races.append(f"{row.memory_key}: {moved} since the run read it")
        return
    if SOURCE_CHANGED_TAG in tags and SOURCE_CHANGED_TAG not in row.tags:
        report.flagged.append(row.memory_key)
    if any(t.startswith("repo:") and t not in row.tags for t in tags):
        report.linked.append(row.memory_key)


async def _delete_row(
    report: ExtractReport,
    row: MemoryRow,
    edges: Sequence[LineageEdge],
    *,
    window: bool = False,
) -> bool:
    """Delete the extractor's row at the version read (nothing in a dry run), its live
    `edges` let go of first (the decision's own, read under its lease: this source's, and
    another source's that names a proposal or no held version): a tombstone under a live
    edge naming the row reads as a person's delete (`lineage.deleted_by_principal`), which
    would hold the decision back once a source states it again. The store drops only a
    live edge, and keeps an erasure-stamped one, the mark that purges the key's versions.
    With `window`, for a row resting on a rolling copy, they are written `retired` instead
    (`_let_go`), so the cascade purges the tombstoned key (R2p). Once the tombstone lands,
    the key's pending proposals turn `superseded`. A drop or stamp that fails, or misses an
    edge rewritten since its read, leaves the row, reported as refused. A tombstone that
    does not land (the row deleted or rewritten since the read) is reported as a race, and
    may put the dropped edges back (`_put_back`); a tombstone write that fails leaves the
    row without its edges, and the next run's backfill gives back this source's. False
    when the row was not deleted."""
    from server.memory.api.models_crud import MemoryDeleteVersionInput
    from server.memory.app.handlers import handle_memory_delete_version

    if report.dry_run:
        return True
    try:
        dropped = await _let_go(row, edges, window=window)
    except Exception as e:  # noqa: BLE001 — the row stays, with its edges, for the next run
        log.warning("decisions extract: edges of %s not let go of: %s", row.memory_key, e)
        report.refused.append(f"{row.memory_key}: {_refusal(e)}")
        return False
    inp = MemoryDeleteVersionInput(
        org=row.org,
        namespace=row.namespace,
        agent=EXTRACTOR_AGENT,
        memory_key=row.memory_key,
        version=row.version,
    )
    out = await handle_memory_delete_version(inp)
    if out.tombstoned:
        await _audit("memory.delete_version", inp, [audit_label.label_of(row)])
        await _supersede_proposals(report, row)
        return True
    # Gone, or rewritten since it was read: the next run judges what is there.
    moved = "deleted" if not out.found else "rewritten"
    report.races.append(f"{row.memory_key}: {moved} since the run read it")
    if dropped:
        await _put_back(report, row, dropped)
    return False


async def _let_go(
    row: MemoryRow, edges: Sequence[LineageEdge], *, window: bool
) -> list[LineageEdge]:
    """Let go of the live `edges` of a row the retire step deletes: dropped
    (`decision_sources.drop_edges`), or with `window`, for a row resting on a rolling copy,
    written `retired`, the rolling leg finding the copy's decisions by their edges: dropped,
    they would leave the versions holding its text with nothing to purge them. Each is
    stamped with the copy's window where it can be (`_stamp_window`), and one a legal hold
    covers takes no cause, which the rolling leg stamps once the hold is released; either
    way the row's tombstone does not read as a person's delete
    (`lineage.deleted_by_principal`). The edges dropped."""
    if not window:
        return await decision_sources.drop_edges(row.org, edges)
    await _retired(row, await _stamp_window(row, edges))
    return []


async def _stamp_window(row: MemoryRow, edges: Sequence[LineageEdge]) -> list[LineageEdge]:
    """Write each live edge of `edges`, of a row resting on a rolling copy, `retired` with
    the copy's window (`lineage.WINDOW_CAUSE`) when it carries no privacy cause and no legal
    hold covers its document, so the cascade purges what rests on it at its next pass,
    early rather than when the copy's range comes due: a tombstoned key whole (R2p), else
    version by version. One another removal marked is left: the cascade purges by its mark
    already. The live edges with no privacy cause a hold covers, every one while the
    namespace's holds cannot be read: the rolling leg stamps them once the hold is
    released, as it does every edge of the source."""
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable

    live = [e for e in edges if e.state == "live" and e.cause not in PRIVACY_CAUSES]
    holds: dict[str, HeldSet | None] = {}
    for ns in sorted({e.doc_namespace for e in live}):
        try:
            holds[ns] = await legal_holds.held_set(row.org, ns)
        except HoldsUnreadable:
            holds[ns] = None
    free: list[LineageEdge] = []
    held: list[LineageEdge] = []
    for e in live:
        found = holds[e.doc_namespace]
        (held if found is None or found.covers(e.source_name, e.source_uri) else free).append(e)
    await _retired(row, free, cause=WINDOW_CAUSE)
    return held


async def _retired(row: MemoryRow, edges: Sequence[LineageEdge], *, cause: str = "") -> None:
    """Write the `edges` of `row` `retired` with `cause`. One rewritten since its read is
    missed (`decision_sources.set_edge_state`), which raises: the next run reads it again."""
    if not edges:
        return
    if await decision_sources.set_edge_state(edges, state="retired", cause=cause) < len(edges):
        raise PreconditionFailedError(
            f"an edge of decision {row.memory_key!r} changed since it was read; mine it again"
        )


async def _supersede_proposals(report: ExtractReport, row: MemoryRow) -> None:
    """Turn the pending proposals of the decision the run just deleted `superseded`: none
    waits on a decision that is gone. A failure is reported as refused; a proposal left
    pending reads as stale, its base no longer the active record."""
    try:
        await placing.supersede_pending(row.org, decision_lineage.memory_key_of(row))
    except Exception as e:  # noqa: BLE001 — the row is deleted; a pending proposal reads stale
        log.warning("decisions extract: proposals of %s not superseded: %s", row.memory_key, e)
        report.refused.append(f"{row.memory_key}: {_refusal(e)}")


async def _put_back(report: ExtractReport, row: MemoryRow, edges: Sequence[LineageEdge]) -> None:
    """Write back the live edges `_delete_row` dropped before a tombstone that did not
    land, each at the version read (an edge written since, such as an erasure stamp,
    outranks it), when the key's newest version is a principal's delete of the row the
    edges name (`lineage.deleted_by_principal`), so that delete still reads as one. Any
    other newest version keeps the edges dropped: none (a namespace erasure or a purge
    took the key's versions and the edges' quotes), a cascade tombstone, a standing row
    (rewritten, which the next run's backfill gives this source's edge), or a
    `memory.delete_version` tombstone, which may be another run's retire of the row and
    would then read as a person's delete (a delete's marker only: no run withdraws, so a
    withdrawal's tombstone is a principal's). A principal's own `memory.delete_version`
    that wins the race, a delete ClickHouse does not hold yet (the Postgres authority's
    publisher lag) and a put-back that fails (reported as refused) leave the edges dropped
    too: nothing writes them again, so that delete does not read as a person's, and a
    later run may write the decision again while a source states it."""
    try:
        with own_write_reads():
            last = await decision_sources.last_versions(row.org, row.namespace, [row.memory_key])
        lv = last.get(row.memory_key)
        if lv is None or lv.trace.startswith(DELETE_VERSION_TRACE):
            return
        # The drop's delete may still be running, but it changes only the parts that
        # existed when it was submitted: an insert at the same version stays.
        back = [e for e in edges if deleted_by_principal(e, lv.memory_id, lv.tombstoned, lv.trace)]
        await decision_sources.write_edges(back, at_read=True)
    except Exception as e:  # noqa: BLE001 — the race is reported; the run goes on
        log.warning("decisions extract: edges of %s not put back: %s", row.memory_key, e)
        report.refused.append(f"{row.memory_key}: {_refusal(e)}")
