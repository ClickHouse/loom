"""code.search over several namespaces.

A request naming `namespaces` runs the single-namespace search once per namespace,
concurrently, and interleaves the per-namespace rankings by RANK, round-robin in the
order given. Scores are never merged: the lexical leg's idf is computed per namespace,
so a 0.71 in one index is not a 0.71 in another — the rank is the one
thing the namespaces share. Two caps bound the request: the single-namespace token
budget (the interleaved list is budgeted again, so a fan-out never serves more than one
namespace's call would — the byte cap) and a wall deadline (a namespace that has not
answered is dropped and disclosed, never waited for — the latency cap). At most
`fanout_cap()` namespaces run at once, the rest waiting their turn inside the same
deadline, which the request's own budget shortens: a namespace that gets its turn late
gets only what is left of that budget, so queueing never stretches the reply past it
(`fanout_timeout_ms`, `budget_left`). Every namespace is authorized before anything
runs, because the transport bound only `namespace`: one unreadable namespace refuses
the whole request; nothing is silently dropped. A repository group's members arrive
authorized (`groups.scope_of`, on the caller's own grants), up to 64 of them. Each
namespace authorized here counts as one the reply serves from (`request_work.note_served`),
whatever its search finds: the run's record of its reads names every namespace the answer
speaks of.

Under an audience that narrows what the caller reads, the list is authorized on the
caller's own grants, then cut to the namespaces the audience reads, and only those are
searched. The rest are counted, not searched: their lexical candidates, at most `_POOL`
each, on the lexemes each one's lexical leg would search for the question alone (while
`code_search_query_max_tokens` is above 0, the rarest there of a question past it), one
statement for the namespaces that search the same lexemes, inside the fan-out's deadline
and under the request's query tag with a step of their own. Each statement of the count
is best effort (`ch.best_effort`): it is sent only when one of the slots the counts of a
process share (`_count_slots`) and a pool slot are free at once, and is otherwise
refused, which leaves the namespaces uncounted; a count sends at most half those slots'
statements at once (`_count_width`). The reply's coverage marks the code leg partly read
and carries the count as `withheld.audience`, left out when it is zero or was not
counted. docs/architecture/sharing.md ("Audiences and code") says when the count is a
lower bound. A count not made (`legs="vector"` runs no lexical leg), refused a slot,
failed or not finished in time is named in `degraded`
(`code_index: audience_uncounted`), so a reply with no count says whether the count
found none or went uncounted. A count names no namespace, row or score.

The fan-out itself is not memoized and writes no trace row of its own: each
per-namespace call goes through the ordinary handler and keeps its memo, its trace row
and its calibration. There is no continuation under fan-out — a cursor pages ONE ranked
pool.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from contextvars import ContextVar
from functools import cache, partial
from typing import TYPE_CHECKING, Any, Literal

from server.auth import reach
from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app import shipments
from server.code.app.search_legs import resolve_deadline_ms
from server.code.domain import deadline as code_deadline
from server.code.domain.repo_groups import MAX_GROUP_MEMBERS
from server.core import cut_deadline, request_work
from server.core.background import bounded_gather
from server.core.ch import (
    BestEffortClaim,
    BestEffortSlots,
    BusyError,
    best_effort,
    best_effort_limit,
    query_step_tag,
    stops_when_cut,
)
from server.core.errors import BackendTimeoutError
from server.core.listed_names import quoted_name, quoted_names
from server.core.read_envelope import LegCoverage, present_coverage
from server.memory.domain.rerank_names import BUILTIN_PICK
from server.settings import settings

if TYPE_CHECKING:
    from server.code.domain.units import CodeUnit
    from server.code.store.index import CodeRepo

SingleSearch = Callable[["CodeSearchInput"], Awaitable["CodeSearchOutput"]]

# The wire model's own cap on `namespaces`; the setting may only lower it.
MAX_NAMESPACES = 8
INTERLEAVE = "rank"
# A later result in a member may fall outside the joined page.
FANOUT_MEMBER = ContextVar("code_search_fanout_member", default=False)
_RISK_ORDER: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "abstain": 3}

# (output, wall ms) per namespace that answered inside the deadline
Answered = dict[str, tuple["CodeSearchOutput", int]]

log = logging.getLogger(__name__)

# Why a count went uncounted, in `degraded`.
_LATE = "the count did not finish in time"
_BUSY = "the ClickHouse slots for best-effort work are busy"

# The abstain reason when the audience reads none of the namespaces named.
_NONE_FOR_AUDIENCE = "the audience reads none of the namespaces named"


async def bounded[T](slots: asyncio.Semaphore, make: Callable[[], Awaitable[T]]) -> T:
    """`make()` once a slot is free. The call is made only then, so a task cancelled
    while it waits leaves no coroutine that was never awaited."""
    async with slots:
        return await make()


async def normalize(inp: CodeSearchInput) -> CodeSearchInput:
    """A one-entry list is the plain single-namespace search on that entry, once
    the entry is authorized: the gate checked `namespace`, not the list."""
    from server.code.app.common import resolve_code_identity

    if len(inp.namespaces) != 1:
        return inp
    org, _ = resolve_code_identity(inp.org, inp.namespaces[0])
    await authorize(org, inp.namespaces)
    return inp.model_copy(update={"namespace": inp.namespaces[0], "namespaces": []})


async def group_scope(inp: CodeSearchInput) -> tuple[str, list[str]]:
    """(org, members) of a search given `repo_group` (`groups.scope_of`), authorized on the
    caller's own grants: under an audience, a member the audience does not read is then
    withheld and counted by `fan_out` rather than refusing the group. A group left with
    one member is searched as that namespace, so the member is authorized again under the
    audience, as a one-entry list is (`normalize`)."""
    from server.code.app import groups

    bound = reach.current()
    with reach.caller_only(bound):
        org, members = await groups.scope_of(inp, op="code.search")
    if len(members) == 1 and bound is not None and bound.narrowed:
        await authorize(org, members)
    return org, members


async def fan_out(
    inp: CodeSearchInput, single: SingleSearch, *, group: str = ""
) -> CodeSearchOutput:
    """The whole fan-out: authorize, validate, run, interleave, budget, disclose. With
    `group`, `namespaces` are the members of that repository group, authorized already."""
    from server.code.app.common import resolve_code_identity
    from server.code.app.spans import set_code_span_attributes

    namespaces = list(inp.namespaces)
    members = len(namespaces)
    org, _ = resolve_code_identity(inp.org, namespaces[0])
    r = reach.current()
    if not group:
        with reach.caller_only(r):
            await authorize(org, namespaces)
    validate(inp, namespaces, cap=MAX_GROUP_MEMBERS if group else None)
    withheld: list[str] = []
    if r is not None and r.narrowed:
        allowed = await reach.audience_allows(org, namespaces, r.audience)
        withheld = [ns for ns in namespaces if ns not in allowed]
        namespaces = [ns for ns in namespaces if ns in allowed]
        for ns in withheld:
            reach.note_withheld(ns)
    # The listwise pick's word is of one ranking's first unit, and its call takes most of
    # the fan-out's deadline: the namespaces are searched without it.
    if inp.rerank == BUILTIN_PICK:
        inp = inp.model_copy(update={"rerank": "none"})
    # A graph is local to one repository. A fan-out shares one request budget.
    if inp.focus_paths or inp.delivered_ranges:
        # A relative path names one checkout. Do not apply it to other repositories.
        inp = inp.model_copy(update={"focus_paths": [], "delivered_ranges": []})
    if inp.connectivity != "off":
        inp = inp.model_copy(update={"connectivity": "off"})
    request_budget = code_deadline.start(resolve_deadline_ms(inp.deadline_ms))
    timeout_ms = fanout_timeout_ms(request_budget)
    from server.code.store.index import CodeRepo

    # The count runs beside the searches, under the same deadline.
    counted = (
        asyncio.ensure_future(_count_withheld(org, inp, withheld, timeout_ms)) if withheld else None
    )
    try:
        # one state read before the members' first index read, one after the last (shipments)
        async with shipments.fan_out_round(CodeRepo(), org, namespaces) as rnd:
            answered, dropped = (
                await run_all(
                    inp, namespaces, single, timeout_ms=timeout_ms, request_budget=request_budget
                )
                if namespaces
                else ({}, [])
            )
            await settle(rnd, answered)
        n_withheld = await counted if counted is not None else None
    except BaseException:
        # the caller was cancelled or a search failed: the count is not waited for
        if counted is not None:
            counted.cancel()
        raise
    # The per-namespace searches noted their shape in their own tasks; the fan-out is
    # priced as the hybrid it runs, a group's as the waves its members may take
    from server.observability.budget_shape import note_budget_shape

    note_budget_shape("group" if group else "hybrid")
    served, tokens = budget(interleave(answered, namespaces, inp.top_k), inp)
    out = assemble(
        inp,
        namespaces,
        answered,
        dropped,
        served,
        tokens,
        timeout_ms=timeout_ms,
        output_model=CodeSearchOutput,
        group=group,
    )
    if withheld:
        _audience_coverage(out, n_withheld)
    set_code_span_attributes(
        fanout=len(namespaces),
        group_members=members if group else None,
        fanout_dropped=len(dropped),
        route=out.route,
        results=len(out.results),
        tokens_returned=out.tokens_returned,
        retrieval_risk=out.retrieval_risk,
        abstain=out.abstain,
        consumer=inp.consumer,
    )
    return out


async def settle(rnd: shipments.Round | None, answered: Answered) -> None:
    """The fan-out's read after, in one statement for every member another Loom instance
    indexes, and each such member's block and coverage note made from it. A member's own
    block was made from the read before; it is replaced here."""
    from server.code.app.common import embedding_coverage_note, fan_out_blocks, rebased_as_of

    if rnd is None:
        return
    for ns, block in (await fan_out_blocks(rnd, list(answered))).items():
        out = answered[ns][0]
        out.as_of = rebased_as_of(out.as_of, block)
        note = await embedding_coverage_note(rnd.repo, rnd.org, ns)
        out.note = "; ".join(n for n in (out.note, note) if n)


async def _count_withheld(
    org: str, inp: CodeSearchInput, withheld: list[str], timeout_ms: int
) -> int | None:
    """The lexical candidates of the `withheld` namespaces, at most `_POOL` each, counted
    on the lexemes each one's lexical leg would search for the question alone
    (`_leg_tokens`), each statement best effort (`_count_slots`), `_count_width()` at
    once and bounded by the claim's deadline. None when the search runs no lexical leg
    (`legs="vector"`), a statement finds the slots for best-effort work busy, or the
    count, its corpus-statistics reads included, fails or does not finish inside
    `timeout_ms`: the reply is then served with no count and names
    `code_index: audience_uncounted` in `degraded`. When the count is a lower bound:
    docs/architecture/sharing.md, "Audiences and code"."""
    from server.observability import degradations

    if inp.legs == "vector":
        # The one request that runs no lexical leg (`_route_before_legs`): what its vector
        # leg reads is not counted, and a lexical count bounds none of it.
        degradations.partial("code_index", "audience_uncounted", "the search runs no lexical leg")
        return None
    seconds = max(0.001, timeout_ms / 1000.0)
    width = asyncio.Semaphore(_count_width())
    # The claim's deadline bounds each statement (`ch.class_timeout_s`).
    claim = BestEffortClaim(_count_slots(), width, deadline=time.monotonic() + seconds)
    try:
        with query_step_tag("audience_count"), best_effort(claim), stops_when_cut():
            return await asyncio.wait_for(_lexical_candidates(org, inp, withheld), seconds)
    except (TimeoutError, BackendTimeoutError):
        # A statement's own bound ends with the claim's deadline, a moment before this
        # wait's: either one may stop the count first.
        degradations.partial("code_index", "audience_uncounted", _LATE)
        return None
    except BusyError:
        # At debug level: busy slots skip the count on every narrowed search.
        log.debug("code.search: no ClickHouse slot free for the audience's withheld count")
        degradations.partial("code_index", "audience_uncounted", _BUSY)
        return None
    except Exception as e:  # noqa: BLE001 — a count that fails leaves the read served
        log.warning("code.search: the audience's withheld count failed: %s", type(e).__name__)
        degradations.partial("code_index", "audience_uncounted", e)
        return None


@cache
def _count_slots() -> BestEffortSlots:
    """The pool slots the counts of what audiences withheld hold at once, process-wide,
    apart from the other kinds of best-effort work (`ch.best_effort_limit`)."""
    return BestEffortSlots(limit=best_effort_limit())


def _count_width() -> int:
    """The statements one count sends at once: half the counts' slots, at least one, as
    one lead call holds half the lead's (`lead.call_slots`), and at most `fanout_cap()`.
    Its claim counts its own statements against those slots, so a count as wide as them
    would refuse any other count, and a count's statements past its width wait for its
    own. From 2 slots (a pool of 16 or more) two counts fit; below that one count takes
    the slot and a second is refused."""
    return min(fanout_cap(), max(1, _count_slots().limit // 2))


async def _lexical_candidates(org: str, inp: CodeSearchInput, withheld: list[str]) -> int:
    """`_count_withheld`'s count: one statement for each list of lexemes the `withheld`
    namespaces' legs search, naming the namespaces that search it, `_count_width()` at
    once. A question within the cap is one list, so one statement."""
    from server.code.app.search.handler import _embedding_model_name
    from server.code.app.search.shared import _scope_of
    from server.code.app.search.state import _POOL
    from server.code.store.index import CodeRepo

    repo = CodeRepo()
    searched_by: dict[tuple[str, ...], list[str]] = {}
    for ns, tokens in (await _leg_tokens(repo, org, inp, withheld)).items():
        if tokens:
            searched_by.setdefault(tuple(tokens), []).append(ns)
    if not searched_by:
        return 0
    model, scope = inp.embedding_model or _embedding_model_name(), _scope_of(inp)
    limits = {"timeout_before_checking_execution_speed": 0, "timeout_overflow_mode": "throw"}
    counts = await bounded_gather(
        _count_width(),
        [
            repo.lexical_candidate_counts(
                org,
                names,
                model,
                list(tokens),
                path_prefix=inp.path_prefix,
                scope=scope,
                cap=_POOL,
                settings=limits,
            )
            for tokens, names in searched_by.items()
        ],
    )
    return sum(n for found in counts for n in found.values())


async def _leg_tokens(
    repo: CodeRepo, org: str, inp: CodeSearchInput, withheld: list[str]
) -> dict[str, list[str]]:
    """The lexemes the lexical leg of each `withheld` namespace would search for the
    question alone (not the identifiers `expand` adds), planned on the text the search
    reads (`_search_text`). While `code_search_query_max_tokens` is above 0, a question
    past it is searched by its rarest lexemes in each namespace, picked from that
    namespace's corpus statistics (`_lexical_terms`): one `code_corpus_stats` call per
    namespace, `_count_width()` at once, for the lexemes the process does not hold. That
    call is one statement, or three for a namespace the hourly snapshot lacks, one of them
    a `uniqExactMerge` over each lexeme asked: about 512, as the tokenizer stops after the
    identifier that reaches 512. Any other question takes no read."""
    from server.code.app.search.lexical import _lexical_terms
    from server.code.app.search.pipeline import _search_text
    from server.code.domain.index import query_trim

    text = _search_text(inp.query, inp.report, {})
    trim = query_trim.plan(text, [], settings.code_search_query_max_tokens, {})
    if not trim.active:
        return dict.fromkeys(withheld, trim.tokens)
    picked = await bounded_gather(
        _count_width(), [_lexical_terms(repo, org, ns, trim.tokens, {}, trim) for ns in withheld]
    )
    return {ns: tokens for ns, (tokens, _idfs) in zip(withheld, picked, strict=True)}


def _audience_coverage(out: CodeSearchOutput, n: int | None) -> None:
    """`out`'s coverage under an audience that cut namespaces: the code leg read partly
    for the audience, and `n` lexical candidates withheld; no count when `n` is zero or
    None (not counted, which `_count_withheld` names in `degraded`). An answer with no
    namespace left to search abstains and says why."""
    if not out.fanout.get("namespaces"):
        out.abstain_code = "no_match"
        out.abstain_reason = _NONE_FOR_AUDIENCE
        out.calibration_explanation = f"fanout: {_NONE_FOR_AUDIENCE}"
    out.coverage = present_coverage(
        [LegCoverage(leg="code", state="partial", reason="audience", hits=len(out.results))],
        withheld={"audience": n} if n else None,
        empty=not out.results,
        view="summary",
        narrowed=True,
    )


async def authorize(org: str, namespaces: list[str], *, op: str = "code.search") -> None:
    """Fail closed: every namespace must be readable by the principal, else the request
    is refused (403) — never trimmed to the readable subset. Shared with the presence
    mode of code.symbol / code.grep. Once admitted, each counts as one the reply serves
    from."""
    from server.auth.authz import row_in_scope
    from server.core.errors import AuthInsufficientError
    from server.operations.base import Role

    verdicts = await asyncio.gather(*(row_in_scope(org, ns, Role.VIEWER) for ns in namespaces))
    refused = [ns for ns, ok in zip(namespaces, verdicts, strict=True) if not ok]
    if refused:
        # Listed together or not at all (`quoted_names`); else the answer counts them.
        listed = quoted_names(refused)
        if listed is not None:
            named = f"namespace(s) [{listed}]"
        else:
            named = f"{len(refused)} of the namespaces named"
        raise AuthInsufficientError(
            f"{op}: not authorized to read {named} in org {quoted_name(org)}"
        )
    for ns in namespaces:
        request_work.note_served(ns)


async def readable_subset(
    org: str, namespaces: list[str]
) -> tuple[list[str], list[dict[str, str]]]:
    """The namespaces the principal may read, and the rest as `{namespace, reason:
    "not_readable"}`. Only for namespaces LOOM added on its own (a release-branch fan-out,
    a trunk or sibling namespace); a list the caller named goes through `authorize`, which
    fails closed. One whose grant could not be read is skipped too and noted
    (`identity: fanout_unverified`), naming no namespace. Each readable one counts as one
    the reply serves from. An answer shows the rest only through `listed_skips`."""
    from server.auth.authz import row_reach
    from server.observability import degradations
    from server.operations.base import Role

    verdicts = await asyncio.gather(*(row_reach(org, ns, Role.VIEWER) for ns in namespaces))
    if None in verdicts:
        degradations.partial("identity", "fanout_unverified")
    readable = [ns for ns, ok in zip(namespaces, verdicts, strict=True) if ok]
    for ns in readable:
        request_work.note_served(ns)
    skipped = [
        {"namespace": ns, "reason": "not_readable"}
        for ns, ok in zip(namespaces, verdicts, strict=True)
        if not ok
    ]
    return readable, skipped


async def listed_skips(org: str, skipped: list[dict[str, str]]) -> list[dict[str, str]]:
    """Those of `skipped` (`readable_subset`'s) whose namespace `code.repos` lists to the
    caller (`repos.listed`) and, under a narrowed audience, the audience reads
    (`authz.audience_withholds`), in order: the ones an answer may name. A namespace
    hidden from the caller, or from the audience the answer is for, is neither named nor
    counted. No skip, no read."""
    from server.auth.authz import audience_withholds
    from server.auth.context import current_auth
    from server.code.app.repos import listed

    shown = await listed(current_auth(), org, [s["namespace"] for s in skipped])
    named = [s for s in skipped if s["namespace"] in shown]
    withheld = await asyncio.gather(*(audience_withholds(org, s["namespace"]) for s in named))
    return [s for s, cut in zip(named, withheld, strict=True) if not cut]


def fanout_cap() -> int:
    """The most namespaces an explicit `namespaces` list may name, and how many one call
    runs at once: `MAX_NAMESPACES`, lowered by the deployment's
    `code_search_fanout_max_namespaces`."""
    return max(1, min(MAX_NAMESPACES, int(settings.code_search_fanout_max_namespaces)))


def fanout_timeout_ms(request_budget: code_deadline.Budget | None) -> int:
    """The fan-out's deadline: `code_search_fanout_timeout_ms`, or the request's budget
    when that is shorter, so a member past it is cut instead of extending the reply."""
    timeout_ms = int(settings.code_search_fanout_timeout_ms)
    return timeout_ms if request_budget is None else min(timeout_ms, request_budget.ms)


def budget_left(request_budget: code_deadline.Budget | None) -> dict[str, int]:
    """The `deadline_ms` of a member whose slot just freed: what is left of the request's
    budget, at least 1 ms because 0 reads as no budget. Empty without a budget."""
    if request_budget is None:
        return {}
    return {"deadline_ms": max(1, request_budget.left_ms())}


def validate(inp: CodeSearchInput, namespaces: list[str], *, cap: int | None = None) -> None:
    """Refuse a list over `cap` (default: the explicit list's, `fanout_cap()`) and a
    cursor."""
    from server.core.errors import ValidationError

    cap = fanout_cap() if cap is None else cap
    if len(namespaces) > cap:
        raise ValidationError(
            f"code.search: {len(namespaces)} namespaces exceed this deployment's fan-out "
            f"cap of {cap}"
        )
    if inp.cursor:
        raise ValidationError(
            "code.search: cursor cannot be combined with namespaces — a continuation "
            "is a point read of ONE ranked pool; page one namespace "
            "at a time"
        )


async def _timed(ns: str, call: Awaitable[CodeSearchOutput]) -> tuple[str, CodeSearchOutput, int]:
    t0 = time.monotonic()
    token = FANOUT_MEMBER.set(True)
    try:
        out = await call
    finally:
        FANOUT_MEMBER.reset(token)
    return ns, out, int((time.monotonic() - t0) * 1000)


async def run_all(
    inp: CodeSearchInput,
    namespaces: list[str],
    single: SingleSearch,
    *,
    timeout_ms: int,
    request_budget: code_deadline.Budget | None = None,
) -> tuple[Answered, list[str]]:
    """Run the single-namespace search per namespace, `fanout_cap()` at once,
    under one deadline that covers the wait for a slot. Each search gets what is left of
    `request_budget` when its slot frees. A namespace still running or
    waiting at the deadline is cancelled and listed as dropped, and its reads stop in
    ClickHouse (`stops_when_cut`); a namespace that failed raises its own error. A
    deadline `timeout_ms` sets before `request_budget` ends is declared to the searches
    (`cut_deadline`)."""

    def search(ns: str) -> Awaitable[tuple[str, CodeSearchOutput, int]]:
        sub = inp.model_copy(
            update={"namespace": ns, "namespaces": [], **budget_left(request_budget)}
        )
        return _timed(ns, single(sub))

    slots = asyncio.Semaphore(fanout_cap())
    loop = asyncio.get_running_loop()
    ends = loop.time() + max(0.001, timeout_ms / 1000.0)
    # The members are cut at `ends`. Set by the fan-out's own timeout, before the request's
    # budget ends, it is a fixed cut declared to them (`cut_deadline`): a member's wait for
    # the local reranker's slot ends before it, no wait is taken for an inference that
    # would end past it, and a head it shortens is the deployment's cut. Set by the
    # budget, it is already each member's own deadline (`budget_left`), which the slot
    # judges by and whose cut names what it shortens (`partial_reason`).
    own = request_budget is None or timeout_ms < request_budget.left_ms()
    cut = cut_deadline.cut_at(ends) if own else nullcontext()
    with stops_when_cut(), cut:
        tasks = {
            ns: asyncio.ensure_future(bounded(slots, partial(search, ns))) for ns in namespaces
        }
    try:
        done, pending = await asyncio.wait(tasks.values(), timeout=max(0.0, ends - loop.time()))
    except BaseException:
        # the caller was cancelled: `wait` leaves its tasks running
        for t in tasks.values():
            t.cancel()
        raise
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    answered: Answered = {}
    for t in done:
        ns, out, ms = t.result()
        answered[ns] = (out, ms)
    dropped = [ns for ns, t in tasks.items() if t in pending]
    return answered, dropped


def interleave(answered: Answered, namespaces: list[str], top_k: int) -> list[CodeUnit]:
    """Round-robin by rank in the given order over the namespaces that
    returned results; each unit is tagged with the namespace that served it."""
    queues: list[tuple[str, deque[CodeUnit]]] = [
        (ns, deque(answered[ns][0].results))
        for ns in namespaces
        if ns in answered and not answered[ns][0].abstain and answered[ns][0].results
    ]
    out: list[CodeUnit] = []
    while queues and len(out) < top_k:
        for ns, q in list(queues):
            if len(out) >= top_k:
                break
            out.append(q.popleft().model_copy(update={"namespace": ns}))
            if not q:
                queues.remove((ns, q))
    return out


def budget(units: list[CodeUnit], inp: CodeSearchInput) -> tuple[list[CodeUnit], int]:
    """The request's token budget, resolved the way the single path resolves
    it, applied to the interleaved list: trailing bodies elide first."""
    from server.code.app.search.shared import page_plan
    from server.code.domain.units import budget_units, estimate_unit_tokens

    plan = page_plan(inp)
    served, _ = budget_units(units, plan.token_budget, bodies=plan.bodies)
    return served, sum(estimate_unit_tokens(u) for u in served)


def _merge_work(
    answered: Answered, namespaces: list[str], dropped: list[str]
) -> dict[str, int | str]:
    work: dict[str, int | str] = {}
    for out, _ms in answered.values():
        for k, v in out.retrieval_work.items():
            # the per-namespace searches run concurrently: a stage's wall is the slowest
            # namespace's, the counters add up
            if isinstance(v, str):
                # a label (risk_source): kept when every namespace agrees, "mixed"
                # otherwise
                work[k] = v if work.get(k, v) == v else "mixed"
            elif k.startswith("stage_ms_"):
                work[k] = max(int(work.get(k, 0)), int(v))
            else:
                work[k] = int(work.get(k, 0)) + int(v)
    work["fanout_namespaces"] = len(namespaces)
    work["fanout_dropped"] = len(dropped)
    return work


def _disclosure(
    answered: Answered, namespaces: list[str], dropped: list[str], *, timeout_ms: int, group: str
) -> dict[str, Any]:
    per: dict[str, Any] = {}
    for ns in namespaces:
        if ns not in answered:
            continue
        out, ms = answered[ns]
        per[ns] = {
            "ms": ms,
            "results": len(out.results),
            "abstain": out.abstain,
            "route": out.route,
            "commit": str(out.as_of.get("commit") or ""),
            "trace_run_id": out.trace_run_id,
        }
    return {
        "namespaces": list(namespaces),
        "interleave": INTERLEAVE,
        "timeout_ms": timeout_ms,
        "per_namespace": per,
        "dropped": list(dropped),
        **({"repo_group": group} if group else {}),
    }


def _partial_disclosure(
    answered: Answered, namespaces: list[str], dropped: list[str]
) -> dict[str, Any]:
    incomplete = [
        (ns, answered[ns][0])
        for ns in namespaces
        if ns in answered and (answered[ns][0].partial or answered[ns][0].epistemic)
    ]
    reasons = [f"{ns}: {out.partial_reason or 'retrieval incomplete'}" for ns, out in incomplete]
    if dropped:
        reasons.append("fan-out deadline: " + ", ".join(dropped))
    return {
        "partial": bool(incomplete or dropped),
        "partial_reason": "; ".join(reasons),
        "epistemic": "partial" if incomplete or dropped else "",
    }


def _lead_as_of(lead: CodeSearchOutput | None, answered: Answered) -> dict[str, Any]:
    as_of = dict(lead.as_of) if lead is not None else {}
    unfinished = shipments.SHIPMENT_UNFINISHED
    if as_of and any(out.as_of.get("stale_reason") == unfinished for out, _ in answered.values()):
        as_of.update(stale=True, stale_reason=unfinished, status="stale")
    return as_of


def assemble(
    inp: CodeSearchInput,
    namespaces: list[str],
    answered: Answered,
    dropped: list[str],
    served: list[CodeUnit],
    tokens: int,
    *,
    timeout_ms: int,
    output_model: type[CodeSearchOutput],
    group: str = "",
) -> CodeSearchOutput:
    """One response from the per-namespace ones: the first namespace that
    answered leads (route, as_of, calibration text, trace id); the risk is
    the best among those that returned; abstain only when none did. The lead's
    `as_of` is marked stale when any namespace was read while a shipment was applied
    (`shipment_unfinished`): its rows are interleaved with the lead's."""
    first = next((answered[ns][0] for ns in namespaces if ns in answered), None)
    returned = [ns for ns in namespaces if ns in answered and not answered[ns][0].abstain]
    lead = answered[returned[0]][0] if returned else first
    # the best (lowest) risk among the namespaces that returned
    risk: Literal["low", "medium", "high", "abstain"] = "abstain"
    for ns in returned:
        if _RISK_ORDER.get(answered[ns][0].retrieval_risk, 3) < _RISK_ORDER[risk]:
            risk = answered[ns][0].retrieval_risk
    n = len(namespaces)
    fanout_note = (
        f"fanout={n} namespaces, ranks interleaved round-robin ({INTERLEAVE}; scores are "
        f"not comparable across namespaces), no continuation under fan-out"
    )
    abstain_reason = (
        ""
        if returned
        else (
            lead.abstain_reason
            if lead is not None
            else f"every namespace missed the {timeout_ms} ms fan-out deadline"
        )
    )
    return output_model(
        results=served,
        next_cursor="",
        has_more=False,
        route=(lead.route if lead is not None else "hybrid") + "+fanout",
        abstain=not returned,
        as_of=_lead_as_of(lead, answered),
        abstain_code=(lead.abstain_code if lead is not None and not returned else ""),
        abstain_reason=abstain_reason,
        retrieval_risk=risk,
        retrieval_confidence=lead.retrieval_confidence if lead is not None else 0.0,
        route_agreement=lead.route_agreement if lead is not None else 0.0,
        calibration_explanation=(
            (lead.calibration_explanation + "; " if lead is not None else "")
            + f"fanout: risk is the best of {returned or 'none'}, dropped={dropped}"
        ),
        tokens_returned=tokens,
        score_explanation=(
            ((lead.score_explanation + ", ") if lead is not None else "") + fanout_note
        ),
        retrieval_work=_merge_work(answered, namespaces, dropped),
        trace_run_id=lead.trace_run_id if lead is not None else "",
        top_similarity=max((answered[ns][0].top_similarity for ns in returned), default=0.0),
        constrained=lead.constrained if lead is not None else False,
        matched_files=lead.matched_files if lead is not None else 0,
        fanout=_disclosure(answered, namespaces, dropped, timeout_ms=timeout_ms, group=group),
        **_partial_disclosure(answered, namespaces, dropped),
        # A namespace still embedding says so, by name
        note="; ".join(
            f"{ns}: {answered[ns][0].note}"
            for ns in namespaces
            if ns in answered and answered[ns][0].note
        ),
    )
