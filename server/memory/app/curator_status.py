"""`curator.status`: what in a namespace needs a person, computed on every call from
rows Loom already holds. The proposal queue in counts, the accepted facts with an open
report that they are incorrect or outdated, a harm report or a failed graded run, with
the namespace's open problem reports in counts and its reported documents
(`report_counts`), and the served facts whose linked code or source document
changed, those whose cited document holds another title or text or is gone included
(`curator_citing`), and those with a link to a memory that is gone (`curator_links`),
which name no write; each other finding names `memory.update_by_id`, guarded by the fact's
current content hash, for a person to run under their own name. A reported fact also
carries the newest correction on its report, whoever opened it, in an id and codes. The
primer measures the
guide and the pinned facts against the startup context's budgets, and two more lists
name the facts
served day after day or to several readers (`memory.pin`), each with its days, readers
and sessions as counts, and the pins nobody labels as used (`memory.unpin`). The
sections are read side by side, then one read cites the live
revision of every fact they list, beside one read of the newest correction on each
listed report. Every answer also says whether the curator's
scheduled pass runs in the namespace, when its next pass is due, how its newest pass
ended and how many repeated questions it gave each code, from the namespace's registry
row and its newest pass row, and lists what the
curator needs there with whether each is met, read through the functions the worker
reads them by (`curator_gates`). For a namespace in `assist` mode the `opinions` section
lists what the model answered about each pending proposal, read back from the pass rows,
and each proposal whose stored opinion is on other text or another revision of the
guide, with which of the two changed and no verdict (`curator_opinions`); in every mode
it reports the namespace's newest request for opinions on chosen proposals, from that
request's row. The `proposals` section also counts the decisions of the last 7 and 30
days from the audit log and, in every mode, those a person made against a stored
opinion. The `budget`
section gives the namespace's daily cost cap and the curator's share of it. The
`stewardship` section counts the items under stewardship by state, as
`stewardship.list` does, and names the inbox of the weekly reminder with the newest
reminder posted there. The `drafts` section counts the drafted answers that wait for
review and lists those whose cited document the request's label condition keeps, each
with the question it answers and the passage it quotes (`curator_draft_status`). Under
the Postgres memory authority the reads start once ClickHouse holds every revision the
namespace committed that the caller's label scope admits
(`pg_validation.published_reads`), and with `stale` asked every such revision under the
derived shadow too; past that wait, or with Postgres down, the call answers that 503. No
model is called and nothing is written. A process computes
`CALLS_AT_ONCE` calls at once, one of an org under a tenant reserve, so the calls
together hold a part of its ClickHouse pool and a call past them waits its turn. Before
its first read a call decides its store figures by its label scope of the namespace and
the org (`request_work.scope_and_withhold`), whichever sections it asks for, and by the
same label state whether it serves the figures of the newest pass and request: the worker
reads every row of the namespace, so a caller whose scope may hide a row or leave out a
set of the shadow (`codes.pass_figures_served`), and for a request's figures one in an
org that may hold a labelled row, reads the ids, times, status, mode and state of the two
rows and `counts_withheld`, and none of their counts. Its wait for publication follows
that scope.
The transport admits a namespace admin with a whole-namespace read scope before any read
here (docs/architecture/curator.md)."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from server.auth import context as auth_context
from server.core import label_scope, naming, request_work
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.label_scope import LabelScope
from server.core.tenant_pool import TenantPool, current_key
from server.identity.api.models_namespace_guide import NamespaceGuideGetOutput
from server.identity.api.models_namespace_tune import TuneApply
from server.identity.app.namespace_guide import current_guide
from server.identity.app.request_scope import request_scope
from server.knowledge.app.corrections import CorrectionLink, newest_for_reports
from server.knowledge.app.report_counts import open_report_counts, reported_targets
from server.memory.api.models_curator import (
    CuratorBudget,
    CuratorCode,
    CuratorCorrectionCount,
    CuratorCorrectionLink,
    CuratorFinding,
    CuratorFindings,
    CuratorFlagged,
    CuratorLastPass,
    CuratorLastReminder,
    CuratorOpinions,
    CuratorPrimer,
    CuratorProposals,
    CuratorQuestionCount,
    CuratorReportedDocument,
    CuratorReports,
    CuratorRequest,
    CuratorSetup,
    CuratorStatusInput,
    CuratorStatusOutput,
    CuratorStewardship,
)
from server.memory.app import curator_draft_status, curator_opinions, stewardship
from server.memory.app import curator_gates as gates
from server.memory.app.code_link_reads import stale_links
from server.memory.app.curator_citing import CitingFinding, stale_citing
from server.memory.app.curator_links import LinkFinding, dangling
from server.memory.app.finding_evidence import revisions_for
from server.memory.app.receipt_reads import broad_readers, row_readers
from server.memory.app.search import pg_validation
from server.memory.domain import curator as codes
from server.memory.domain.context_layout import (
    _tokens_estimate,
    author_label,
    escape_data,
    guide_item,
    tokens_of,
)
from server.memory.domain.decision_schema import SOURCE_CHANGED_TAG
from server.memory.domain.provenance import CURATOR_ACTOR
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import curator as store
from server.memory.store import reminders as reminder_store
from server.memory.store.reads import RowKey, statuses_by_ids
from server.memory.store.rows import KeyInNamespace, key_in_namespace
from server.observability import degradations
from server.observability.budget import budget_snapshot
from server.settings import settings
from server.tasks.app import reminders as reminder_tasks
from server.tasks.app import run
from server.tasks.app.inbox_notices import inbox_owned_by
from server.tasks.domain.session_runs import pass_started_s, request_filed_s

log = logging.getLogger(__name__)

# A flagged fact is an accepted one: served, and not in a conflict, which the conflicts
# list already holds.
_ACCEPTED = ("active",)


@dataclass(frozen=True, slots=True)
class _Listed:
    """A fact a section lists and why, before its live revision is read."""

    memory_id: str
    code: str
    count: int = 0
    ref: str = ""
    # A pin candidate's readers and their sessions; None when they were not counted.
    readers: int | None = None
    sessions: int | None = None
    # A restored copy with the same ID cannot answer for a different writer or key.
    at_key: KeyInNamespace | None = None
    version: int | None = None
    stored_namespace: str | None = None


@dataclass(frozen=True, slots=True)
class _Reasons:
    """What the `stale` section read, in the order it lists it: the stale code links and
    the tagged rows, at most `depth` of each, then the cited documents and the links to
    gone memories, which are read whole. `links_full` is whether the link read came back
    full, which `links` can be short of (`_code_linked`). `width` is how many facts the
    next read of revisions covers."""

    links: list[_Listed]
    links_full: bool
    tagged: list[_Listed]
    whole: list[_Listed]
    depth: int
    width: int

    def ordered(self) -> tuple[list[_Listed], bool]:
        """The reasons in the section's order as far as that order is known, and whether
        it stops at a read that came back full: what comes after it there is read only by
        asking that read for more."""
        known: list[_Listed] = []
        tagged_full = len(self.tagged) >= self.depth
        for read, full in ((self.links, self.links_full), (self.tagged, tagged_full)):
            known += read
            if full:
                return known, True
        return known + self.whole, False

    def window(self) -> tuple[_Listed, ...]:
        """The first of `ordered`, as far as it names `width` facts."""
        known, _ = self.ordered()
        facts: set[str] = set()
        for end, found in enumerate(known):
            facts.add(found.memory_id)
            if len(facts) > self.width:
                return tuple(known[:end])
        return tuple(known)


@dataclass(frozen=True, slots=True)
class _Section:
    """The facts a section lists, cut to its limit, or why it lists none. `partial` is
    the code of what a listed section leaves out, and `citing_unavailable` why the
    `stale` section lists no fact for its cited document, `links_unavailable` why it
    lists none for a link to a memory that is gone. `reports` is the namespace's
    open problem reports, which the `flagged` section alone carries."""

    listed: tuple[_Listed, ...] = ()
    unavailable: str = ""
    partial: str = ""
    citing_unavailable: str = ""
    links_unavailable: str = ""
    reports: CuratorReports | None = None
    # The `stale` section's alone: what it may list, and what it read, of which `listed`
    # is the first part. Which reason still stands is known once its revision is read.
    limit: int | None = None
    reasons: _Reasons | None = None

    @property
    def count(self) -> int:
        return len(self.listed) if self.limit is None else self.limit


@dataclass(frozen=True, slots=True)
class _Pin:
    """A pinned fact and the tokens its value spends at startup."""

    memory_id: str
    tokens: int
    version: int
    at_key: KeyInNamespace
    stored_namespace: str


# The calls a process computes at once; a call past them waits its turn. A call that
# names no section holds 27 ClickHouse connections at its widest: two such calls leave
# the other operations 10 of the default pool of 64 (`LOOM_CH_POOL_MAXSIZE`), and
# three ask for more than that pool holds, so a statement past it waits and is refused
# once it has waited `ch_pool_wait_ms`. The bound is on the calls that are computing: a
# call that raises gives its turn back while the statements gathered beside the failed
# one still run. The turns keep the tenant reserve: under one, an org computes one call
# at a time.
CALLS_AT_ONCE = 2  # not a setting: one call's width against the default pool sets it
_computing = TenantPool(lambda: CALLS_AT_ONCE)


@contextlib.asynccontextmanager
async def _turn() -> AsyncIterator[None]:
    """One of the process's `CALLS_AT_ONCE` turns for the caller's tenant key, waited
    for until one the key may take is free. The turns keep the tenant reserve."""
    turns, key = _computing, current_key()
    await turns.enter(None, key)
    try:
        yield
    finally:
        turns.give(key)


async def handle_curator_status(input: CuratorStatusInput) -> CuratorStatusOutput:
    # Several sections read labelled rows by the names and hold nothing on their own: the
    # scope and the org decide the store figures once, before the first read.
    scope = await request_work.scope_and_withhold(input.org, [input.namespace])
    served = await _figures_served(input.org, input.namespace, scope)
    # The barrier is taken before a turn: a call waiting for ClickHouse to publish holds
    # no part of the pool.
    names, judged = [input.namespace], scope
    if "stale" in (input.sections or codes.STATUS_SECTIONS):
        # A link is judged by the rows at its ends under every name the caller reads, and
        # a memory written again under a label and not yet in ClickHouse reads as gone. No
        # version a publication request lets in is served here, so none is waited for.
        judged = label_scope.without_requested(scope)
        readable = label_scope.read_names(judged, table="loom.memory")
        names = list(dict.fromkeys([*names, *readable]))
    async with pg_validation.published_reads(input.org, names, scope=judged), _turn():
        return await _status(input, served=served)


@dataclass(frozen=True, slots=True)
class _Served:
    """Whether a caller is served the figures of the newest pass and of the newest
    request, the worker's rows."""

    pass_figures: bool
    request_figures: bool


async def _figures_served(org: str, ns: str, scope: LabelScope) -> _Served:
    """Which of the worker's figures the caller is served, decided by its label state
    alone, before any read, whatever rows the namespace holds. A pass's go by
    `codes.pass_figures_served`, and a request's only to a caller served the pass's. A
    request's `asked` can count a proposal that carries a removal its filer held when it was
    filed, and its row keeps no label of the proposals it names, so a scope read later
    cannot vouch for the count: its figures go to such a caller only in an org that may hold
    no labelled row (`label_scope.may_hold_labelled_rows`, true in an org that ever stored a
    removal entry or a label set), as the hold audit's erasures count does, and to a request
    with no caller, which has no reader to hide a row from."""
    if not codes.pass_figures_served(scope, ns):
        return _Served(pass_figures=False, request_figures=False)
    if auth_context.current_auth() is None:
        return _Served(pass_figures=True, request_figures=True)
    labelled = await label_scope.may_hold_labelled_rows(org)
    return _Served(pass_figures=True, request_figures=not labelled)


async def _status(input: CuratorStatusInput, *, served: _Served) -> CuratorStatusOutput:
    wanted = set(input.sections) or set(codes.STATUS_SECTIONS)
    org, ns = input.org, input.namespace
    (
        (running, proposals, flagged, stale, pin, (primer, unpin)),
        judged,
        budget,
        attention,
        drafts,
    ) = await asyncio.gather(
        asyncio.gather(
            _running(org, ns),
            _proposals(org, ns) if "proposals" in wanted else _not_asked(),
            _flagged(org, ns, input.limit) if "flagged" in wanted else _not_asked(),
            _stale(org, ns, input.limit) if "stale" in wanted else _not_asked(),
            _pin(org, ns, input.limit) if "pin" in wanted else _not_asked(),
            _pinned(org, ns, input.limit, primer="primer" in wanted, unpin="unpin" in wanted),
        ),
        # One read serves the section and the counts the queue's section shows of it.
        _judged(org, ns, overridden="proposals" in wanted, pass_figures=served.pass_figures)
        if wanted & {"proposals", codes.OPINIONS}
        else _not_asked(),
        _budget(org, ns) if codes.BUDGET in wanted else _not_asked(),
        _stewardship(org, ns) if codes.STEWARDSHIP in wanted else _not_asked(),
        curator_draft_status.drafts(org, ns, input.candidate_ids)
        if codes.DRAFTS in wanted
        else _not_asked(),
    )
    opinions, against = judged or (None, None)
    if proposals is not None and opinions is not None:
        proposals = proposals.model_copy(
            update={
                "with_opinion": len(opinions.items),
                "opinion_withheld": len(opinions.withheld),
                **_overridden(against),
            }
        )
    # One read for the report: the live revision of every fact its lists show. Beside
    # it, once the sections gave their connections back, the namespace's newest request
    # for opinions and the newest correction on each reported fact's report.
    lists = (flagged, stale, pin, unpin)
    shown = {f.memory_id for s in lists if s is not None for f in s.listed}
    cite = functools.partial(_cited_revisions, org, ns, for_update=True)
    revisions, request, links = await asyncio.gather(
        cite(shown),
        newest_request(org, ns) if codes.OPINIONS in wanted else _not_asked(),
        _corrections(org, ns, flagged),
    )
    if stale is not None:
        stale, revisions = await _filled(org, ns, stale, revisions, cite, asked=shown)
    if opinions is not None:
        newest = _request_shown(request, served.request_figures)
        opinions = opinions.model_copy(update={"request": newest})
    return CuratorStatusOutput(
        mode=running.mode,
        state=running.state,
        next_due_at=running.next_due_at,
        last_pass=_pass_shown(running.last_pass, served.pass_figures),
        setup=running.setup,
        mirrored_source=running.mirrored,
        mirrored_source_note=codes.MIRRORED_SOURCE_NOTE if running.mirrored else "",
        proposals=proposals,
        flagged=_flagged_findings(org, ns, flagged, revisions, links),
        stale=_findings(org, ns, stale, revisions),
        primer=primer,
        pin=_findings(org, ns, pin, revisions),
        unpin=_findings(org, ns, unpin, revisions),
        opinions=_asked_opinions(opinions, input) if codes.OPINIONS in wanted else None,
        budget=budget,
        stewardship=attention,
        drafts=drafts,
    )


async def _not_asked() -> None:
    return None


async def _judged(
    org: str, ns: str, *, overridden: bool, pass_figures: bool
) -> tuple[CuratorOpinions, curator_opinions.Overridden | None]:
    """The model's opinions of the pending proposals and, with `overridden`, the count
    of the decisions people made against a stored opinion. Both read the namespace's
    stored opinions: one read of them a call serves the two. The count is read after
    the opinions, so the two hold no more connections than the opinions alone. A caller
    not served the pass's figures (`pass_figures`) is listed no `proposal_changed`
    entry (`curator_opinions.current_opinions`)."""
    if not overridden:
        return await curator_opinions.current_opinions(org, ns, pass_figures=pass_figures), None
    # The count reads the stored opinions in every mode: read first, they serve both.
    read = await curator_opinions.read_lookback(org, ns)
    opinions = await curator_opinions.current_opinions(org, ns, read, pass_figures=pass_figures)
    return opinions, await curator_opinions.overridden(org, ns, read)


def _overridden(found: curator_opinions.Overridden | None) -> dict[str, Any]:
    """What the `proposals` section says of `found`, the decisions against the model's
    opinion; nothing for a call that did not count them."""
    if found is None:
        return {}
    return {
        "overridden_30d": found.count,
        "overridden_since": None
        if found.since_s is None
        else _at(datetime.fromtimestamp(found.since_s, UTC)),
        "overridden_unavailable": found.unavailable,
    }


async def _stewardship(org: str, ns: str) -> CuratorStewardship:
    """The namespace's items under stewardship by state, from the derivation
    `stewardship.list` counts with, and where its weekly reminder goes. The inbox is
    read first; the counts, whether the namespace still owns the inbox and the newest
    reminder posted there are then read side by side, and with no inbox named no task
    is read. A namespace with more items than one derivation reads gets no counts and
    still its reminder fields. A read that fails is said, in the section and in
    `degraded`, and fills no field: a count of 0 would read as nothing waiting."""
    try:
        inbox = await reminder_store.reminder_inbox(org, ns)
        derived, owned, last = await asyncio.gather(
            stewardship.attention(org, ns, naive_utc_now()),
            inbox_owned_by(org, ns, inbox) if inbox else _not_asked(),
            reminder_tasks.last_reminder(org, ns, inbox) if inbox else _not_asked(),
        )
    except Exception as e:  # noqa: BLE001 — an unread section is said, and the others are served
        degradations.partial("curator.status", "stewardship_unread", e)
        return CuratorStewardship(unavailable=codes.UNREADABLE)
    return CuratorStewardship(
        by_state=derived.by_state,
        nobody_to_act=derived.nobody_to_act,
        reminder_inbox=inbox,
        inbox_ok=bool(owned),
        last_reminder=None
        if last is None
        else CuratorLastReminder(
            task_id=last.task_id,
            week=last.week,
            status=last.status,
            created_at=_at(last.created_at),
        ),
        unavailable=codes.TOO_LARGE if derived.too_large else "",
    )


def _asked_opinions(
    opinions: CuratorOpinions | None, input: CuratorStatusInput
) -> CuratorOpinions | None:
    """The opinions the call asked for, served and withheld alike: those on
    `memory_ids` when it names any, else the ones on the newest proposals, `limit` of
    each list. The namespace's newest request is served with either."""
    if opinions is None:
        return None
    named = set(input.memory_ids)
    if named:
        return CuratorOpinions(
            items=[o for o in opinions.items if o.memory_id in named],
            withheld=[w for w in opinions.withheld if w.memory_id in named],
            unavailable=opinions.unavailable,
            request=opinions.request,
        )
    return CuratorOpinions(
        items=opinions.items[: input.limit],
        withheld=opinions.withheld[: input.limit],
        unavailable=opinions.unavailable,
        request=opinions.request,
    )


async def newest_request(org: str, ns: str) -> CuratorRequest | None:
    """The namespace's newest request for opinions, from its row of the run ledger,
    read through the statement every read of a request uses; None for a namespace with
    none. Its state is derived now, from the row's status and two times, so a row no
    worker closed reads as one a worker closed. A metadata that is no JSON object
    reads as empty: the request still answers, with zeros."""
    rows = await run.request_rows(org, [ns], 0, 1)
    if not rows:
        return None
    row = rows[0]
    metadata = run.pass_metadata(row)
    facts = codes.request_facts(metadata)
    model, calls, spend_usd = codes.model_facts(metadata)
    filed_s = request_filed_s(str(row["run_id"]))
    return CuratorRequest(
        request_id=str(row["run_id"]),
        state=codes.request_state(
            status=str(row["status"]),
            outcome=facts.outcome,
            filed_s=filed_s,
            taken_s=facts.taken_s,
            now_s=int(time.time()),
        ),
        filed_at=_at(datetime.fromtimestamp(filed_s, UTC)),
        asked=facts.asked,
        answered=curator_opinions.answered(metadata),
        calls=calls,
        usd=spend_usd if facts.priced else None,
        model=model if model in codes.REQUEST_MODEL_TITLES else "",
        model_title=codes.REQUEST_MODEL_TITLES.get(model, ""),
    )


def _request_shown(request: CuratorRequest | None, served: bool) -> CuratorRequest | None:
    """`request` as a caller is served it. The worker that ran it reads every row of the
    namespace, and its filer may have named proposals the caller is not served, so a
    caller not served its figures (`served` false, `_figures_served`) reads its id,
    filing time and state and none of its counts, its spend or its stop code."""
    if served or request is None:
        return request
    return CuratorRequest(
        request_id=request.request_id,
        state=request.state,
        filed_at=request.filed_at,
        usd=None,
        counts_withheld=True,
    )


def _pass_shown(last: CuratorLastPass | None, served: bool) -> CuratorLastPass | None:
    """`last` as a caller is served it. A pass reads every row of the namespace, so a
    caller not served its figures (`served` false, `_figures_served`) reads the row's id,
    start, status and mode, which its schedule decides, and nothing its work decided: how
    it ended, how long it ran, what it counted, called a model for or spent."""
    if served or last is None:
        return last
    return CuratorLastPass(
        run_id=last.run_id,
        started_at=last.started_at,
        status=last.status,
        outcome="",
        duration_ms=0,
        mode=last.mode,
        counts_withheld=True,
    )


@dataclass(frozen=True, slots=True)
class _Running:
    """Whether the scheduled pass runs in a namespace, and its newest pass."""

    mode: str
    state: codes.State
    next_due_at: str | None
    last_pass: CuratorLastPass | None
    setup: list[CuratorSetup]
    # Whether the namespace has an active mirrored source.
    mirrored: bool


async def _mirrored(org: str, ns: str) -> bool:
    """Whether the namespace has an active mirrored source, as the question walk reads
    it. A registration that cannot be read answers true, as the walk counts it, and the
    answer's `degraded` says so, as for an unread prerequisite."""
    try:
        return bool(await gates.mirrored_source(org, ns))
    except Exception as e:  # noqa: BLE001 — an unread registration counts as mirrored
        log.warning("curator: mirrored_source could not be read: %s", type(e).__name__)
        degradations.partial("curator.status", "prerequisite_unread", "mirrored_source")
        return True


def _at(at: datetime) -> str:
    """`at` as the run ledger serves a time: UTC, to the millisecond."""
    return to_naive_utc(at).isoformat(timespec="milliseconds") + "Z"


async def _running(org: str, ns: str) -> _Running:
    """The state of the scheduled pass in the namespace: one read of its registry row
    and one of its newest pass row, of any age, through the statement every read of a
    pass uses, beside the read of every prerequisite and of the namespace's mirrored
    sources. A pass can run on a deployment
    whose switch is set and whose every live replica has the mode's migration, which is
    what a tick waits for: the state takes both from the `setup` entries the answer
    lists, so it never reads `ok` where the list says a pass cannot run."""
    mode, rows, setup, mirrored = await asyncio.gather(
        store.pass_mode(org, ns),
        run.pass_rows(org, [ns], 0, 1),
        gates.setup(org, ns),
        _mirrored(org, ns),
    )
    met = {entry.code: entry.met for entry in setup}
    row = rows[0] if rows else None
    newest = None if row is None else (pass_started_s(str(row["run_id"])), str(row["status"]))
    state, due_s = codes.run_state(
        mode=mode,
        deployment_on=met["deployment_on"] and met["fleet_ready"],
        newest=newest,
        now_s=int(time.time()),
        cadence_s=int(settings.curator_cadence_seconds),
    )
    return _Running(
        mode=mode,
        state=state,
        next_due_at=None if due_s is None else _at(datetime.fromtimestamp(due_s, UTC)),
        last_pass=None if row is None else _last_pass(row),
        setup=setup,
        mirrored=mirrored,
    )


async def _budget(org: str, ns: str) -> CuratorBudget:
    """The namespace's daily cost cap and its spend over the current hour and the 24
    before it, with the curator's share of each: the read the cap gates make
    (`budget_snapshot`), for the operation the model step's calls are recorded under.
    The spend is read for a namespace with no cap too. A cap or a spend that cannot be
    read says so, in the section and in `degraded`, and shows no figure."""
    try:
        snapshot = await budget_snapshot(org, ns, operation=gates.OPERATION, for_status=True)
    except Exception as e:  # noqa: BLE001 — an unread budget is said, never shown as nothing spent
        degradations.partial("curator.status", "budget_unread", e)
        return CuratorBudget(unavailable=codes.UNREADABLE)
    # The cap is stored as a 32-bit float: rounded, it reads as it was set.
    cap = round(snapshot.cap, 6)
    return CuratorBudget(
        cap_usd=cap,
        spent_24h_usd=round(snapshot.spent, 6),
        curator_cap_usd=codes.curator_cap(cap, float(settings.curator_cap_share)),
        curator_spent_24h_usd=round(snapshot.own, 6),
    )


def _last_pass(row: Any) -> CuratorLastPass:
    """A pass row as the answer shows it: the row's own columns, and of its metadata the
    mode, the outcome, the counts, what its model work did, the repeated questions it
    counted by code and the reported facts its correction step counted by code. A
    metadata that is no JSON object reads as empty."""
    metadata = run.pass_metadata(row)
    mode, outcome, counts = codes.pass_facts(metadata)
    model, llm_calls, spend_usd = codes.model_facts(metadata)
    maintenance = metadata.get("maintenance")
    return CuratorLastPass(
        maintenance={
            key: value
            for key, value in maintenance.items()
            if key in ("preview", "matched", "changed", "skipped", "incomplete")
            and type(value) is int
            and 0 <= value <= 100
        }
        if isinstance(maintenance, dict)
        else {},
        run_id=str(row["run_id"]),
        started_at=_at(row["started_at"]),
        status=str(row["status"]),
        outcome=outcome,
        duration_ms=int(row.get("duration_ms") or 0),
        mode=mode,
        counts=counts,
        model=model,
        llm_calls=llm_calls,
        spend_usd=spend_usd,
        questions=[
            CuratorQuestionCount(code=code, title=codes.QUESTION_TITLES[code], count=count)
            for code, count in codes.question_facts(metadata).items()
        ],
        # A code with no title of its own, a cancel's or a plan refusal's, is its title.
        corrections=[
            CuratorCorrectionCount(
                code=code, title=codes.CORRECTION_TITLES.get(code, code), count=count
            )
            for code, count in codes.correction_facts(metadata).items()
        ],
    )


async def count_sections(
    org: str, ns: str, sections: Collection[str], limit: int, *, cap_s: float | None = None
) -> dict[str, tuple[int, str]]:
    """What a scheduled pass stores of each of `sections`: the number of findings the
    section lists, at most `limit` (the pending proposals for `proposals`, 1 for a
    `primer` over a startup budget), and the code of a section that cannot be computed.
    The sections are read one after the other, then one read cites the live revision of
    every fact they list, as for the answer but with no hash, and each counts the facts
    the answer shows (`_shown`). No fact a section lists is returned. `stale` waits
    until ClickHouse holds every revision under the namespace and its derived shadow but
    a parked one, no longer than `cap_s`; past that wait it is `unreadable`, and the
    others are counted in the time the pass has left."""
    out: dict[str, tuple[int, str]] = {}
    async with contextlib.AsyncExitStack() as held:
        if "stale" in sections:
            # A pass has no caller, and a link is judged by the rows of every label set
            # under both names.
            wait = pg_validation.published_reads(org, naming.key_names(ns), cap_s=cap_s)
            try:
                await held.enter_async_context(wait)
            except pg_validation.UNPUBLISHED_ERRORS as e:
                degradations.partial("curator.status", "links_unread", e)
                out["stale"] = (0, codes.UNREADABLE)
                sections = [s for s in sections if s != "stale"]
        return out | await _counted(org, ns, sections, limit)


async def _counted(
    org: str, ns: str, sections: Collection[str], limit: int
) -> dict[str, tuple[int, str]]:
    """`count_sections` once its wait is over."""
    out: dict[str, tuple[int, str]] = {}
    if "proposals" in sections:
        queue = await _proposals(org, ns)
        out["proposals"] = (queue.pending, queue.unavailable)
    found: dict[str, _Section] = {}
    for name, read in (("flagged", _flagged), ("stale", _stale), ("pin", _pin)):
        if name in sections:
            found[name] = await read(org, ns, limit)
    primer, unpin = await _pinned(
        org, ns, limit, primer="primer" in sections, unpin="unpin" in sections
    )
    if primer is not None:
        out["primer"] = (int(primer.over), primer.unavailable)
    if unpin is not None:
        found["unpin"] = unpin
    # No write is offered: neither the write targets of an id nor a hash is read.
    shown = {f.memory_id for s in found.values() for f in s.listed}
    cite = functools.partial(_cited_revisions, org, ns, hashes=False)
    revisions = await cite(shown)
    if "stale" in found:
        found["stale"], revisions = await _filled(
            org, ns, found["stale"], revisions, cite, asked=shown
        )
    for name, section in found.items():
        out[name] = (len(_shown(ns, section, revisions)), section.unavailable)
    return out


async def _proposals(org: str, ns: str) -> CuratorProposals:
    """The queue in counts, with what was accepted and rejected over 7 and 30 days.
    Decisions under more labels than one count judges are not counted: the decision
    counts are 0 and `decided_unavailable` says why, and the queue's counts are served.
    The decisions against the model's opinion are the handler's to add: a scheduled
    pass, which stores these counts, reads neither the stored opinions nor a decision
    row for them."""
    queue, filed, decided = await asyncio.gather(
        store.proposal_queue(org, ns),
        store.proposals_filed(org, ns),
        store.proposal_decisions(org, ns),
    )
    proposals = CuratorProposals(
        pending=queue["pending"],
        oldest_days=queue["oldest_days"],
        filed_7d=filed,
        over_scan_cap=queue["pending"] > settings.memory_proposals_scan_cap,
    )
    if decided is None:
        return proposals.model_copy(update={"decided_unavailable": codes.TOO_LARGE})
    return proposals.model_copy(
        update={**decided, "decided_7d": decided["accepted_7d"] + decided["rejected_7d"]}
    )


async def _reported(org: str, ns: str, limit: int) -> tuple[list[_Listed], CuratorReports]:
    """The accepted facts with an open `incorrect` or `outdated` report, most open
    reports first, each with its newest report's id, and the namespace's open reports:
    the counts by kind, when the oldest was filed, and the reported documents the
    namespace holds, `limit` of them. A report names one row identity, and the fact
    listed is the row at it: a target with no accepted row there, a mirrored copy and an
    address the namespace holds no document at are counted as not listed. With more
    targets than the scan cap, or under the Postgres authority more open reports on them
    than `knowledge_reports_scan_cap`, nothing is listed and no memory is read; with a
    report read that failed nothing is counted either, and the answer says so: a count
    of 0 would read as no open report."""
    try:
        counts, found = await asyncio.gather(
            open_report_counts(org, ns), reported_targets(org, ns, store.SCAN_CAP)
        )
    except Exception as e:  # noqa: BLE001 — an unread report table is said and must not fail the status
        degradations.partial("curator.status", "reports_unread", e)
        return [], CuratorReports(unavailable=codes.UNREADABLE)
    reports = CuratorReports(
        missing=counts.missing,
        incorrect=counts.incorrect,
        outdated=counts.outdated,
        remove=counts.remove,
        oldest_at=None if counts.oldest_at is None else _at(counts.oldest_at),
    )
    if found.filled:
        return [], reports.model_copy(update={"unavailable": codes.TOO_LARGE})
    at = {(t.agent, t.user_id, t.session_id, t.key): t for t in found.targets if t.kind == "memory"}
    rows = await store.rows_by_identity(org, ns, list(at), statuses=_ACCEPTED)
    ids = {
        (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"])): str(
            r["id"]
        )
        for r in rows
    }
    # In the targets' order, which the statement gave: most open reports first.
    listed = [
        _Listed(
            ids[identity],
            codes.PROBLEM_REPORTED,
            t.reports,
            t.newest_report_id,
            at_key=identity,
        )
        for identity, t in at.items()
        if identity in ids
    ]
    documents = [
        CuratorReportedDocument(source_uri=t.key, count=t.reports, ref=t.newest_report_id)
        for t in found.targets
        if t.held
    ]
    return listed, reports.model_copy(
        update={
            "documents": documents[:limit],
            "not_listed": len(found.targets) - len(listed) - len(documents),
        }
    )


async def _flagged(org: str, ns: str, limit: int) -> _Section:
    """Facts with an open `incorrect` or `outdated` report first, most open reports
    first, then harm reports, most first, then the facts failed graded runs relied on,
    most runs first. A harm report and a failed run never age out, so with them first a
    namespace with `limit` of them would list no reported fact. Each harm and failed-run
    read asks for one row over the scan cap: getting it means more
    facts are reported than the section reads, so its list would be cut, and the section
    then lists nothing and still serves the open reports."""
    cap = store.SCAN_CAP
    harmed, failed, (reported, reports) = await asyncio.gather(
        store.harmed(org, ns, limit=cap + 1),
        store.failed_keys(org, ns, statuses=_ACCEPTED, limit=cap + 1),
        _reported(org, ns, limit),
    )
    if max(len(harmed), len(failed)) > cap:
        return _Section(unavailable=codes.TOO_LARGE, reports=reports)
    fails = {str(f["memory_key"]): int(f["fails"]) for f in failed}
    statuses, by_key = await asyncio.gather(
        statuses_by_ids(org, ns, [str(h["id"]) for h in harmed], scope=request_scope()),
        store.rows_by_key(org, ns, list(fails), statuses=_ACCEPTED, limit=cap + 1),
    )
    # A run names a key, and every identity that holds the key holds a fact under it.
    if len(by_key) > cap:
        return _Section(unavailable=codes.TOO_LARGE, reports=reports)
    # A deleted fact's status reads `deleted`, so it is not an accepted one.
    accepted = {s["memory_id"] for s in statuses if s["status"] in _ACCEPTED}
    listed = reported + [
        _Listed(str(h["id"]), codes.HARM_REPORTED, count=int(h["harm"]))
        for h in harmed
        if str(h["id"]) in accepted
    ]
    # A person's kept version holds the shared row's identity and id under the shadow:
    # the two rows are one fact.
    held = {(str(r["id"]), key_in_namespace(r)): r for r in by_key}
    by_fails = sorted(
        held.values(),
        key=lambda r: (-fails[str(r["memory_key"])], str(r["memory_key"]), str(r["id"])),
    )
    listed += [
        _Listed(
            str(r["id"]),
            codes.GRADED_FAILS,
            count=fails[str(r["memory_key"])],
            at_key=key_in_namespace(r),
        )
        for r in by_fails
    ]
    return _Section(tuple(listed[:limit]), reports=reports)


async def _corrections(
    org: str, ns: str, flagged: _Section | None
) -> dict[str, CorrectionLink] | None:
    """The newest correction on the report of each reported fact the `flagged` section
    lists, by report id: one statement for all of them. No read, and no link, for a
    section that lists no reported fact. None when the read failed, which the section
    then says: a fact with no link would read as one nobody prepared a correction for."""
    listed = flagged.listed if flagged is not None else ()
    refs = [f.ref for f in listed if f.code == codes.PROBLEM_REPORTED and f.ref]
    if not refs:
        return {}
    try:
        return await newest_for_reports(org, ns, refs)
    except Exception as e:  # noqa: BLE001 — a failed correction read must not fail the status
        degradations.partial("curator.status", "corrections_unread", e)
        return None


async def _stale(org: str, ns: str, limit: int) -> _Section:
    """Stale code links first, newest check first, then the facts tagged as having a
    changed source, newest write first, then the facts whose cited document changed or
    is gone, newest write first, less those the tag already lists. `stale_links` lists
    only served facts, and only links into repositories the caller may read. The facts
    of the third kind are all listed or none: where they were not all judged the
    section says why and keeps the other kinds. Last, under the same rule, the facts with
    a link to a memory that is gone, in key order; such a fact is listed beside any other
    reason it has. The first two are read `limit` at a time, and further where a reason
    proves obsolete (`_filled`)."""
    # Never past the cap, so no limit settles a list a smaller one could not.
    depth = min(limit, store.SCAN_CAP + 1)
    linked, tagged, (citing, citing_unavailable, gone, links_unavailable) = await asyncio.gather(
        _code_linked(org, ns, depth),
        _source_tagged(org, ns, depth),
        _citing_then_linked(org, ns),
    )
    whole = [
        _Listed(
            f.memory_id,
            f.code,
            ref=f.ref,
            at_key=f.at_key,
            version=f.version,
            stored_namespace=f.stored_namespace,
        )
        for f in citing
    ]
    whole += [
        _Listed(
            f.memory_id,
            codes.DANGLING_LINK,
            count=f.count,
            ref=codes.linked_memory_ref(f.gone_key),
            at_key=f.at_key,
        )
        for f in gone
    ]
    links, links_full = linked
    reasons = _Reasons(links, links_full, tagged, whole, depth=depth, width=2 * limit)
    return _Section(
        reasons.window(),
        citing_unavailable=citing_unavailable,
        links_unavailable=links_unavailable,
        limit=limit,
        reasons=reasons,
    )


async def _code_linked(org: str, ns: str, depth: int) -> tuple[list[_Listed], bool]:
    """The stale code links, at most `depth`, and whether their read came back full.
    Under Postgres a link whose memory took a newer version leaves after the read's cut,
    so a full read can list fewer than `depth`, or none, with more links behind it."""
    read: list[int] = []
    links = [
        _Listed(
            str(a["memory_id"]),
            codes.STALE_LINK,
            ref=codes.link_ref(str(a["path"]), str(a["qualified_name"])),
            at_key=key_in_namespace(a),
            version=int(a["version"]),
            stored_namespace=a.get("stored_namespace"),
        )
        for a in await stale_links(org, ns, limit=depth, on_read=read.append)
    ]
    return links, sum(read) >= depth


async def _source_tagged(org: str, ns: str, depth: int) -> list[_Listed]:
    rows = await store.rows_tagged(
        org, ns, SOURCE_CHANGED_TAG, statuses=SERVED_STATUSES, limit=depth
    )
    return [
        _Listed(
            str(r["id"]),
            codes.SOURCE_CHANGED,
            at_key=key_in_namespace(r),
            version=int(r["version"]),
            stored_namespace=str(r["namespace"]),
        )
        for r in rows
    ]


async def _cited_revisions(
    org: str, ns: str, ids: set[str], **how: Any
) -> dict[str | RowKey, dict[str, Any]]:
    """The live revision of each of `ids` the caller is served, read `how` the caller of
    `revisions_for` asks, the ids bound a field at a time (`chunks`)."""
    found: dict[str | RowKey, dict[str, Any]] = {}
    for part in list(chunks(sorted(ids))) or [[]]:
        samples = [{"memory_id": i} for i in part]
        found |= await revisions_for(org, ns, samples, scope=request_scope(), **how)
    return found


async def _filled(
    org: str,
    ns: str,
    section: _Section,
    revisions: dict[str | RowKey, dict[str, Any]],
    cite: Callable[[set[str]], Awaitable[dict[str | RowKey, dict[str, Any]]]],
    *,
    asked: set[str],
) -> tuple[_Section, dict[str | RowKey, dict[str, Any]]]:
    """The `stale` section with enough read that it lists the first `limit` of what it
    would list with no limit, and the revisions that decide it. `asked` names the ids
    `revisions` were read for, the other sections' among them: none is read again. A
    reason proves obsolete only when its fact's revision is read (`_shown`). While the
    list is short, the next reasons are cited, then a read that came back full is asked
    for twice as many, and only then does a later reason take a place. Where `SCAN_CAP`
    rows of such a read do not settle it, the section answers `too_large` with no item. A
    full list, and one whose reasons were all cited, takes no read here."""
    reasons = section.reasons
    cited = set(asked)
    while reasons is not None and len(_shown(ns, section, revisions)) < section.count:
        known, full = reasons.ordered()
        if len(section.listed) < len(known):
            reasons = replace(reasons, width=2 * reasons.width)
        elif not full:
            break
        elif reasons.depth <= store.SCAN_CAP:
            reasons = await _deeper(org, ns, reasons)
        else:
            # Which reason comes next is not known: a list that could be cut is absent.
            return replace(section, listed=(), unavailable=codes.TOO_LARGE), revisions
        section = replace(section, listed=reasons.window())
        if new := {f.memory_id for f in section.listed} - cited:
            cited |= new
            revisions = {**revisions, **await cite(new)}
    return section, revisions


async def _deeper(org: str, ns: str, reasons: _Reasons) -> _Reasons:
    """`reasons` with each read that came back full asked for twice as many, `SCAN_CAP`
    and one at the most."""
    depth = min(2 * reasons.depth, store.SCAN_CAP + 1)
    links, links_full, tagged = reasons.links, reasons.links_full, reasons.tagged
    if links_full:
        links, links_full = await _code_linked(org, ns, depth)
    if len(tagged) >= reasons.depth:
        tagged = await _source_tagged(org, ns, depth)
    return replace(reasons, links=links, links_full=links_full, tagged=tagged, depth=depth)


async def _citing_then_linked(
    org: str, ns: str
) -> tuple[list[CitingFinding], str, list[LinkFinding], str]:
    """`_citing`, then `_linked`: one after the other, so the section holds no more
    connections than the wider of the two."""
    return *await _citing(org, ns), *await _linked(org, ns)


async def _linked(org: str, ns: str) -> tuple[list[LinkFinding], str]:
    """The facts with a link to a memory that is gone, and '' when every such link was
    judged; none, and the code that says why, as for `_citing`."""
    try:
        findings, cut = await dangling(org, ns, store.SCAN_CAP)
    except Exception as e:  # noqa: BLE001 — a failed link read is said, never shown as nothing dangling
        degradations.partial("curator.status", "links_unread", e)
        return [], codes.LINKS_UNAVAILABLE
    return ([], codes.TOO_LARGE) if cut else (findings, "")


async def _citing(org: str, ns: str) -> tuple[list[CitingFinding], str]:
    """The facts whose cited document changed or is gone, and '' when every such fact
    was judged. With more of them than the scan cap, or a read that failed, none is
    listed and the code says which: a part of the list would read as all of it."""
    try:
        findings, cut = await stale_citing(org, ns, store.SCAN_CAP)
    except Exception as e:  # noqa: BLE001 — a failed citing read is said, never shown as nothing stale
        degradations.partial("curator.status", "citing_unread", e)
        return [], codes.CITING_UNAVAILABLE
    return ([], codes.TOO_LARGE) if cut else (findings, "")


async def _pin(org: str, ns: str, limit: int) -> _Section:
    """The facts served on enough of the last days, and those served to enough readers
    in them, that are served facts now and not pinned: a proposal, a rejected or a
    deleted fact is no candidate. Most days first, then most readers, then by id. The
    days come from the served-read log and the readers from the read record, each read
    counted for the row whose revision its receipt names, and only for a row the caller
    reads (`_broad_rows`). With the read record not counted, the section lists the
    facts of the day rule alone and says so in `partial`."""
    cap = store.SCAN_CAP
    served, counted = await asyncio.gather(
        store.served_days(
            org,
            ns,
            window_days=codes.PIN_WINDOW_DAYS,
            min_days=codes.PIN_MIN_DAYS,
            statuses=SERVED_STATUSES,
            limit=cap + 1,
        ),
        _broad_rows(org, ns, cap),
    )
    if len(served) > cap:
        return _Section(unavailable=codes.TOO_LARGE)
    days = {str(s["id"]): int(s["days"]) for s in served}
    by_row = counted or {}
    wide = {i for i, (readers, _, _) in by_row.items() if readers >= codes.PIN_MIN_READERS}
    # The served-days read returns candidates alone: live, not pinned, with a served status.
    # The others are read by the name each is stored in, where its served days are too.
    others = await store.unpinned_ids(org, ns, sorted(wide - set(days)), statuses=SERVED_STATUSES)
    candidates = set(days) | {i for _name, i in others}
    # A fact that qualifies by its readers alone was served on fewer days than the day
    # rule reads, or on none the log holds.
    days |= await store.served_days_of(org, sorted(others), window_days=codes.PIN_WINDOW_DAYS)
    listed = []
    for i in candidates:
        readers, sessions, at_key = by_row.get(i, (None, None, None))
        listed.append(
            _Listed(
                i,
                codes.SERVED_OFTEN,
                count=days.get(i, 0),
                readers=readers,
                sessions=sessions,
                at_key=at_key,
            )
        )
    listed.sort(key=lambda f: (-f.count, -(f.readers or 0), f.memory_id))
    return _Section(
        tuple(listed[:limit]), partial="" if counted is not None else codes.BREADTH_UNREAD
    )


async def _broad_rows(
    org: str, ns: str, cap: int
) -> dict[str, tuple[int, int, KeyInNamespace]] | None:
    """The readers and sessions the read record counts for the pin window of each served
    row the caller reads, with the row's identity and key, by memory id; None when the
    record was not counted: receipts are off, a read failed or was refused at its bound,
    or the keys or the rows it counts are more than `cap`. The keys come first, each
    counted over every row's receipts under it (`broad_readers`), and then the rows the
    caller reads under them (`row_readers`), each counting the receipts of its own
    versions alone, held to the same rule: a key two rows hold counts for each by its own
    receipts, and a row the caller's labels hide adds none of its readers to another.
    Those rows are the namespace's own, so a person's kept version in the shadow takes no
    readers. An id held at two keys there, as a restored copy holds it, keeps one row's
    counts, and the revision read leaves such a fact out (`ambiguous_id`). A deployment
    that switched receipts off chose it, so that case sends no statement and notes
    nothing."""
    if not settings.read_receipts_enabled:
        return None
    try:
        keys = await broad_readers(
            org,
            ns,
            window_days=codes.PIN_WINDOW_DAYS,
            min_readers=codes.PIN_MIN_READERS,
            min_days=codes.PIN_MIN_DAYS,
            limit=cap + 1,
            statuses=SERVED_STATUSES,
        )
        if len(keys) > cap:
            return None
        rows = await row_readers(
            org,
            ns,
            [str(k["item_key"]) for k in keys],
            window_days=codes.PIN_WINDOW_DAYS,
            min_readers=codes.PIN_MIN_READERS,
            min_days=codes.PIN_MIN_DAYS,
            limit=cap + 1,
            statuses=SERVED_STATUSES,
        )
    except Exception as e:  # noqa: BLE001 — an unread record is said, never shown as no broad fact
        degradations.partial("curator.status", codes.BREADTH_UNREAD, e)
        return None
    if len(rows) > cap:
        return None
    return {
        str(r["id"]): (int(r["readers"]), int(r["sessions"]), key_in_namespace(r)) for r in rows
    }


async def _pinned(
    org: str, ns: str, limit: int, *, primer: bool, unpin: bool
) -> tuple[CuratorPrimer | None, _Section | None]:
    """The primer and the unpin findings. Both start from the namespace's pinned facts,
    which are read once; None for each one that was not asked for."""
    if not (primer or unpin):
        return None, None
    cap = store.SCAN_CAP
    rows = await store.pinned_rows(org, ns, statuses=SERVED_STATUSES, limit=cap + 1)
    # None for more pins than the read holds: neither their tokens nor the least used
    # of them can be told from a part.
    pins = None if len(rows) > cap else await _pins(org, ns, rows)
    measured, lifted = await asyncio.gather(
        _primer(org, ns, pins) if primer else _not_asked(),
        _unpin(org, ns, pins, limit) if unpin else _not_asked(),
    )
    return measured, lifted


async def _pins(org: str, ns: str, rows: list[dict[str, Any]]) -> list[_Pin]:
    """Each pinned row with the tokens of its value as the startup context prints it, in
    the order given. A pin revised after it was listed can have no row left at the
    version listed; it is left out, since its text was not measured."""
    chars = await store.shown_chars(org, ns, rows)
    return [
        _Pin(
            str(r["id"]),
            tokens_of(chars[key]),
            int(r["version"]),
            key_in_namespace(r),
            str(r["namespace"]),
        )
        for r in rows
        if (key := store.citation_key(r)) in chars
    ]


def _guide_shown(guide: NamespaceGuideGetOutput) -> str:
    """The guide as the startup context shows it: its item, escaped. The budget is spent
    by all of it, the line naming its revision, writer and summary included."""
    writer = author_label([guide.updated_by])
    return escape_data(guide_item(guide.revision, writer, guide.summary, guide.content))


async def _primer(org: str, ns: str, pins: list[_Pin] | None) -> CuratorPrimer:
    """The guide and the pinned facts against their startup budgets. With more pins than
    were read, the pinned counts are left out and the section says why. `over` is then
    true: the read holds several times the pins the budget does at a token each."""
    guide = await current_guide(org, ns)
    guide_tokens = _tokens_estimate(_guide_shown(guide)) if guide.found else 0
    pinned_tokens = sum(p.tokens for p in pins or ())
    return CuratorPrimer(
        guide_tokens=guide_tokens,
        guide_budget_tokens=codes.GUIDE_BUDGET_TOKENS,
        pinned=len(pins or ()),
        pinned_tokens=pinned_tokens,
        pinned_budget_tokens=codes.PINNED_BUDGET_TOKENS,
        over=pins is None
        or guide_tokens > codes.GUIDE_BUDGET_TOKENS
        or pinned_tokens > codes.PINNED_BUDGET_TOKENS,
        unavailable="" if pins is not None else codes.TOO_LARGE,
    )


async def _unpin(org: str, ns: str, pins: list[_Pin] | None, limit: int) -> _Section:
    """The pins with no `used` label in the window, in key order, then, while the pins
    left are over their startup budget, the least used of those first. Where no fact of
    the namespace the caller reads has a `used` label, a pin without one is not known to
    be unused, so the section lists nothing and says why. A label on a pin answers that
    already, so the namespace is probed only when no pin has one."""
    if pins is None:
        return _Section(unavailable=codes.TOO_LARGE)
    if not pins:
        return _Section()
    used = await store.used_since(
        org, [(p.stored_namespace, p.memory_id) for p in pins], days=codes.UNPIN_UNUSED_DAYS
    )
    if not used and not await store.usage_labelled(org, ns):
        return _Section(unavailable=codes.NO_USAGE_LABELS)
    # Each pin counts the labels recorded under its own name and spends its own tokens: a
    # person can hold two pins of one id, the shared row's and their kept version, so each
    # is lifted with its own count.
    uses = [(p, used.get((p.stored_namespace, p.memory_id), 0)) for p in pins]
    listed = [
        _Listed(
            p.memory_id,
            codes.UNUSED_PIN,
            version=p.version,
            at_key=p.at_key,
            stored_namespace=p.stored_namespace,
        )
        for p, n in uses
        if not n
    ]
    kept = [((p, n), p.tokens, n) for p, n in uses if n]
    listed += [
        _Listed(
            p.memory_id,
            codes.OVER_BUDGET_PIN,
            count=n,
            version=p.version,
            at_key=p.at_key,
            stored_namespace=p.stored_namespace,
        )
        for p, n in codes.over_budget(kept)
    ]
    return _Section(tuple(listed[:limit]))


def _shown(
    ns: str, section: _Section, revisions: Mapping[Any, dict[str, Any]]
) -> list[tuple[_Listed, Mapping[str, Any]]]:
    """The facts of `section` the answer shows, each with its live revision, in the
    section's order and `section.count` at most: what the answer lists and the scheduled
    pass counts. A fact with no live revision is left out: it changed after the section
    read it. So is a fact the revision names at another key, version or namespace than
    the section found it at, except an unpin pin `_pin_copy` judges by its own row, and
    a fact whose count is kept by its id (harm reports, days served) where the report
    reads the id at several keys. The revision read, over
    the rows the report reads, decides it: the count of an id's write targets takes only
    the write away (`_apply`) and leaves the fact listed."""
    shown: list[tuple[_Listed, Mapping[str, Any]]] = []
    cited: set[str] = set()
    for f in section.listed:
        revision = _pin_copy(f, revisions.get(f.memory_id), ns)
        if (
            revision is None
            # Usage and pin eligibility are counted by ID even when a reader
            # count also identifies the key.
            or ((f.at_key is None or f.code == codes.SERVED_OFTEN) and revision.get("ambiguous_id"))
            or (f.at_key is not None and key_in_namespace(revision) != f.at_key)
            or (f.version is not None and int(revision["version"]) != f.version)
            or (
                f.stored_namespace is not None
                and revision.get("stored_namespace", ns) != f.stored_namespace
            )
        ):
            continue
        if f.code in (codes.SOURCE_CHANGED, codes.SOURCE_GONE):
            if f.memory_id in cited:
                continue
            cited.add(f.memory_id)
        shown.append((f, revision))
        if len(shown) == section.count:
            break
    return shown


def _findings(
    org: str, ns: str, section: _Section | None, revisions: Mapping[Any, dict[str, Any]]
) -> CuratorFindings | None:
    """A section's findings (`_shown`), each with its key and the write that applies it,
    where there is one; None for a section that was not asked for."""
    if section is None:
        return None
    items = [
        CuratorFinding(
            memory_id=f.memory_id,
            memory_key=str(revision["memory_key"]),
            agent=str(revision["agent"]),
            user_id=str(revision["user_id"]),
            session_id=str(revision["session_id"]),
            code=f.code,
            title=codes.FINDING_TITLES[f.code],
            count=f.count,
            readers=f.readers,
            sessions=f.sessions,
            ref=f.ref,
            apply=_apply(org, ns, f.code, revision),
        )
        for f, revision in _shown(ns, section, revisions)
    ]
    # The one code a section carries as `partial` is the pin section's.
    partial = (
        CuratorCode(code=section.partial, title=codes.BREADTH_UNREAD_TITLE)
        if section.partial
        else None
    )
    return CuratorFindings(
        items=items,
        unavailable=section.unavailable,
        partial=partial,
        citing_unavailable=section.citing_unavailable,
        links_unavailable=section.links_unavailable,
    )


def _pin_copy(f: _Listed, revision: dict[str, Any] | None, ns: str) -> Mapping[str, Any] | None:
    """The revision a finding of `f` is judged by: the one the read cites for its id. An
    `unpin` finding is one stored copy of its id: a person's kept version beside the
    shared row, or a restored copy at another key, is a pin of its own (`_unpin`), and
    the read cites one copy an id. A pin it does not cite, while it cites another copy of
    the id under the other name at the pin's key, or at another key while it reads the id
    at several keys (`ambiguous_id`), is judged as the read of the pinned rows listed it,
    and names no write: no write names that copy alone. The revision read alone decides
    it, over the rows the report reads, as it decides what `_shown` leaves out."""
    if revision is None or f.code not in (codes.UNUSED_PIN, codes.OVER_BUDGET_PIN) or not f.at_key:
        return revision
    same_key = key_in_namespace(revision) == f.at_key
    # The cited copy is judged by its revision, so one revised or unpinned since the
    # pinned rows were read is left out at its version check; a copy at another key, with
    # the id read at that key alone, is the pin moved, left out at its key check.
    if (same_key and revision.get("stored_namespace", ns) == f.stored_namespace) or not (
        same_key or revision.get("ambiguous_id")
    ):
        return revision
    agent, user_id, session_id, memory_key = f.at_key
    return {
        "memory_id": f.memory_id,
        "memory_key": memory_key,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "version": f.version,
        "stored_namespace": f.stored_namespace,
        "not_one_target": True,
    }


def _flagged_findings(
    org: str,
    ns: str,
    section: _Section | None,
    revisions: Mapping[Any, dict[str, Any]],
    links: Mapping[str, CorrectionLink] | None,
) -> CuratorFlagged | None:
    """The `flagged` section's findings with the open reports it carries, each reported
    fact with the newest correction on its report. `links` is None when the corrections
    could not be read: no finding carries one then, and the section says so."""
    findings = _findings(org, ns, section, revisions)
    if findings is None or section is None:
        return None
    for finding in findings.items:
        link = (links or {}).get(finding.ref)
        if link is not None and finding.code == codes.PROBLEM_REPORTED:
            finding.correction = CuratorCorrectionLink(
                correction_id=link.correction_id,
                state=link.state,
                result=link.result,
                plan_state=link.plan_state,
                by_curator=link.opened_by == CURATOR_ACTOR,
            )
    reports = section.reports
    if reports is not None:
        # Count targets that disappeared or changed hands after the first read.
        omitted = sum(f.code == codes.PROBLEM_REPORTED for f in section.listed) - sum(
            item.code == codes.PROBLEM_REPORTED for item in findings.items
        )
        if omitted:
            reports = reports.model_copy(update={"not_listed": reports.not_listed + omitted})
    return CuratorFlagged(**dict(findings), reports=reports, corrections_unavailable=links is None)


def _apply(org: str, ns: str, code: str, revision: Mapping[str, Any]) -> TuneApply | None:
    """The write that applies a finding of `code` to the fact at `revision`. A revision
    or a pin is guarded by the hash `memory.get` serves for the fact, which is what the
    write compares; the stored column can differ from it. The person supplies the value,
    so those arguments are not complete. An unpin changes no content and carries no hash."""
    from server.operations.registry import OPERATIONS_BY_NAME

    def write(op: str, args: dict[str, Any], *, complete: bool, guard: str) -> TuneApply:
        return TuneApply(
            op=op,
            args={"org": org, **args},
            args_complete=complete,
            required_role=OPERATIONS_BY_NAME[op].required_role.name.lower(),
            guard=guard,
        )

    # An ID edit can address another key. Even a key-based unpin may reach
    # a different copy under the writer's own labels.
    if revision.get("ambiguous_id") or revision.get("not_one_target"):
        return None
    # A link is retracted by the person who wrote it, one author at a time, and a new text
    # for the fact leaves the link in place: no one write fixes the finding.
    if code == codes.DANGLING_LINK:
        return None
    # '' for a fact whose hash a report does not cite (high sensitivity, a value over
    # the report's hash bound): an empty `if_match_sha256` guards nothing, so such a
    # fact is listed without a guarded write.
    sha = str(revision["content_sha256"])
    if code not in (codes.SERVED_OFTEN, codes.UNUSED_PIN, codes.OVER_BUDGET_PIN):
        if not sha:
            return None
        args = {"memory_id": str(revision["memory_id"]), "if_match_sha256": sha}
        return write(codes.APPLY_OP, args, complete=False, guard=codes.APPLY_GUARD)
    # A pin and an unpin address the fact as `memory.set` does: by its key, under the
    # identity that holds it.
    row = {"namespace": ns} | {
        c: str(revision[c]) for c in ("agent", "user_id", "session_id", "memory_key")
    }
    if code != codes.SERVED_OFTEN:
        return write(codes.UNPIN_OP, row, complete=True, guard=codes.UNPIN_GUARD)
    if not sha:
        return None
    args = {**row, "if_match_sha256": sha}
    return write(codes.PIN_OP, args, complete=False, guard=codes.APPLY_GUARD)
