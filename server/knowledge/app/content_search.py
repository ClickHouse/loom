"""A search of content namespaces on their shards
(docs/architecture/content-shards.md#a-content-search). Postgres mode only: ClickHouse-only
and Loom Lite keep main's search and never call this module, and no namespace is served from
it until the content tier's cutover routes `knowledge.search` here.

A search resolves its namespaces through the directory and the caller's access scope, embeds
its query once for each serving model, plans the lexical leg's reads from the scope's term
statistics (`content_bm25`), and sends one candidate statement to each shard in scope, all
at once, on the shard's search service: both legs over every slice of the scope the shard
holds, filtered by the caller's bitmaps while they scan, reading no table by key but the
postings ranges (`content_search.candidate_sql`). The union of the shards' vector candidates
is rescored by int8 in rounds (`vector_leg.rescore_rounds`), a drained shard asked for more
below its bound only when a round may need them; beside the rounds, the best C lexical
candidates are completed from `chunk_terms` in one keyed statement a shard. The two legs are
fused by reciprocal rank over a depth of each (`fusion_depth`): the setting's, or three
times the page and at least 20 when that is more, as main's search fuses. The rounds send at
least that depth to rescoring, up to `content_rescore_limit`, and no later round lengthens
the fused list. The page alone is checked: one statement a shard holding one of the page's
candidates or its margin's reads their heads by key, checks them, and reads the passing page
candidates' segments; the margin replaces what the check refused, and a refill round reads
more of the fused list only once the margin runs out. One Postgres statement reads the
page's source keys.

A statement a shard has not answered by the shard's p95 for its kind is sent again on a new
connection to the same service, and the first answer wins (`hedged`). The search answers by
its deadline, its scope class's budget: each stage (the embeds, the term statistics and the
shards' plans, the candidate statements, rescoring and completion, the page) waits until its
own cut-off, the deadline less each later stage's p99 over this process's searches of the
class but never sooner than a share of the time left, and that share alone while a later
stage is not timed yet (`content_search.cut_off`). A shard that has not answered by then, or
whose plan or statement failed, loses its part of the answer, and so does the lexical leg
when the term statistics were not read; the coverage says so without naming the shard. An
early page, which a caller asks for, says so too. Searches that miss the same plan share one
read of it, as those that miss the same term statistics do (`content_bm25`): a search that
stops waiting at its cut-off leaves the read running, and it fills the cache. A read older
than `content_shared_read_budgets` of the class's budgets may have stalled, so a later search
sends its own. A shared read counts on no search's scan slots, so one search's refusal fails
no other.

With the glossary leg (`content_glossary`), the query's match against governed definitions
runs beside the scope resolution and the embeds, its other names join each candidate
statement's lexical leg and completion, and at most a quarter of the page is a passage they
alone found, each served with the name its text holds.

A search given the query's candidate keys also runs the exact-key leg beside rescoring
(`_keys_leg`, docs/architecture/content-shards.md#the-exact-key-leg), fused with the other
legs by its own weight. A search with no key sends none of its statements.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import functools
import hashlib
import logging
import math
import time
import uuid
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from server.core import (
    background,
    ch,
    ch_request_cost,
    content_directory,
    content_placement,
    pg,
    request_work,
)
from server.core.background import TaskSet
from server.core.content_directory import Entry
from server.core.content_placement import Verdict
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
from server.core.naming import is_mirror_name
from server.core.read_envelope import LegCoverage
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.embedding import content as content_embedding
from server.knowledge.api.models_knowledge import GlossaryResult
from server.knowledge.app import (
    access_scope,
    content_bm25,
    content_glossary,
    document_rules,
    glossary_search,
    org_lists,
    recall_check,
    vector_leg,
)
from server.knowledge.app.content_glossary import Match
from server.knowledge.app.lexical_leg import PAGES_RANKED
from server.knowledge.app.search_legs import fused_rows, read_fusion
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.app.vector_leg import ShardCandidates
from server.knowledge.domain import content_glossary as glossary_domain
from server.knowledge.domain import content_postings, content_seal, ranked_page, segments
from server.knowledge.domain import content_search as domain
from server.knowledge.domain.access_groups import AccessScope, MirroredCopy
from server.knowledge.domain.content_glossary import Synonyms
from server.knowledge.domain.content_postings import (
    Hit,
    LexicalPlan,
    QueryPair,
    ScopeStats,
    Summed,
    TermRead,
)
from server.knowledge.domain.content_search import (
    HEDGE_AT,
    SET_ASIDE_AT,
    AnswerTimes,
    ChunkKey,
    Fused,
)
from server.knowledge.domain.vector_lists import Candidate, Rescored, SliceStats
from server.knowledge.store import content_search as store
from server.knowledge.store import shard_holds, source_keys, vector_codes
from server.knowledge.store.content_search import HeadCheck, KeyRead, PageKey, ShardAnswer
from server.knowledge.store.lexical import KEYS_GROUP_SHORTLIST
from server.knowledge.store.vector_codes import LegQuery
from server.llm.embedding_route import Reads
from server.memory.domain.definitions import Name
from server.observability.budget_shape import note_budget_shape
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS

log = logging.getLogger(__name__)

OP: Final = "knowledge.search"
# The budget shapes of a content search, by the class of its scope.
ONE: Final = "content_one"
SOME: Final = "content_some"
ORG: Final = "content_org"
# The statement kinds a process times, per shard, for its hedges.
CANDIDATES: Final = "candidates"
FOLLOW_UP: Final = "follow_up"
RESCORE: Final = "rescore"
COMPLETION: Final = "completion"
PAGE: Final = "page"
SEGMENTS: Final = "segments"
KEYS: Final = "keys"
KEY_GROUP: Final = "key_group"
# The coverage reason of a page still short after its last refill round.
PAGE_SHORT: Final = "page_short"
# The coverage reason of the namespaces whose chunks wait for a vector, or are outside their
# org's embedding cap, searched by their words alone (not at all by a vector-only search).
UNEMBEDDED: Final = "unembedded"
# The lexical leg's plan of a scope with no term statistics: it reads nothing.
_NO_LEXICAL: Final = LexicalPlan(Summed(0, 0.0, {}), (), (), {}, {})


class Stage(StrEnum):
    """The stages after the embeds and the plans, which a process times whole, per scope
    class, for each earlier stage's cut-off."""

    # The candidate statements.
    CANDIDATES = "candidates"
    # Rescoring, with its follow-ups and completion.
    RESCORING = "rescoring"
    # The page, with its refills, segments and source keys.
    PAGE = "page"


@dataclass(frozen=True)
class ContentHit:
    """One passage of the page: its document's namespace, address, title and tags, its
    content version, chunk and window text, its fused score, its rank in each leg, for one
    only the glossary leg's names found, the name its text holds, its head's stored class
    and revision, whether its segment's section is noise, and the query's keys its chunk
    holds, when the exact-key leg ranked it."""

    namespace: str
    source_uri: str
    title: str
    tags: tuple[str, ...]
    content_version: int
    chunk: int
    text: str
    score: float
    vector_rank: int | None
    lexical_rank: int | None
    glossary_name: str | None = None
    source_class: str = ""
    revision: int = 0
    noise: bool = False
    keys_rank: int | None = None
    keys_matched: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContentAnswer:
    """A content search's answer: its page; its coverage entries, which name readable
    namespaces only and never a shard; and how many shards were in scope and how many of
    them answered the candidate statement."""

    hits: list[ContentHit]
    coverage: list[LegCoverage]
    shards: int
    answered: int
    glossary: GlossaryResult | None = None


def scope_class(namespaces: int, *, whole_org: bool) -> str:
    """The budget shape of a search over `namespaces` namespaces, or over the whole org."""
    if whole_org:
        return ORG
    return ONE if namespaces <= 1 else SOME


def budget_s(shape: str) -> float:
    """The deadline of a search of class `shape`, in seconds after it starts."""
    return OP_SHAPE_BUDGETS_P99_MS[OP][shape] / 1000


# -- hedging ------------------------------------------------------------------------------

# This process's answer times by (shard, statement kind), and its stage times by (scope
# class, stage): never shared, so each process, and each build during a rolling upgrade,
# hedges and sets its cut-offs on what it saw.
_times: dict[tuple[int, str], AnswerTimes] = {}
_stage_times: dict[tuple[str, Stage], AnswerTimes] = {}
# The losing statements' cancellations, which the winner's answer does not wait for.
_cancels = TaskSet()


def answer_times(shard: int, kind: str) -> AnswerTimes:
    return _times.setdefault((shard, kind), AnswerTimes())


def stage_times(shape: str, stage: Stage) -> AnswerTimes:
    return _stage_times.setdefault((shape, stage), AnswerTimes())


def _percentile(shard: int, kind: str, q: float) -> float | None:
    """The `q` percentile of this process's recent answer times of `kind` from `shard`,
    None while it has timed fewer than `content_hedge_min_samples`."""
    return answer_times(shard, kind).percentile(
        q, window=settings.content_hedge_window, least=settings.content_hedge_min_samples
    )


def reset() -> None:
    """This process's answer and stage times and slice statistics forgotten, as a process
    just started holds none: tests start from it, and so do the content scale ladder's fully
    cold searches (`bench/content_scale_load.py`)."""
    _times.clear()
    _stage_times.clear()
    _slice_stats.clear()


def _query_id() -> str:
    """A statement's query id, which a hedge kills the loser by: the request's own
    (`<request_id>:<n>:<nonce>`), or a random one outside a request."""
    return ch_request_cost.request_query_id(ch.current_query_tag()) or uuid.uuid4().hex


async def _fresh_client(shard: int) -> ch.ContentShardClient:
    """A new client of the shard's search service, on a connection of its own, which the
    service's balancer may send to another replica."""
    found = await content_directory.get_shard(shard)
    warehouse = await content_directory.get_warehouse(found.warehouse)
    client = ch.ContentShardClient(*content_directory.search_route(found, warehouse))
    await client.connect_once()
    return client


type _Running[T] = dict[asyncio.Future[T], tuple[ch.ContentShardClient, str]]


async def _cancel[T](running: _Running[T], fresh: ch.ContentShardClient | None) -> None:
    """Stop each statement of `running` by its query id, then close the hedge's client."""
    for task in running:
        task.cancel()
    await asyncio.gather(*running, return_exceptions=True)
    for client, query_id in running.values():
        try:
            await store.cancel(client, query_id)
        except Exception as e:  # noqa: BLE001 — a statement the kill missed ends at its own timeout
            log.info("content search: a losing statement was not killed (%s)", type(e).__name__)
    if fresh is not None:
        await fresh.disconnect()


async def hedged[T](
    shard: int,
    kind: str,
    run: Callable[[ch.ContentShardClient, str], Awaitable[T]],
    ns_ids: Collection[int],
) -> T:
    """`run(client, query_id)` on the shard's search service, its statements tagged with the
    namespaces `ns_ids` they read (`ch.namespaces_tag`). Once this process has timed
    `content_hedge_min_samples` answers of `kind` from the shard, a statement not answered
    by their p95 is sent again on a new connection, the first answer wins, and the other is
    cancelled by its query id after the answer. The winner's time joins the shard's
    times."""
    wait = _percentile(shard, kind, HEDGE_AT)
    client = await content_directory.search_client(shard)
    started = time.monotonic()
    first_id = _query_id()
    with ch.namespaces_tag(ns_ids):
        first = asyncio.ensure_future(run(client, first_id))
    running: _Running[T] = {first: (client, first_id)}
    fresh: ch.ContentShardClient | None = None
    try:
        if wait is not None:
            await asyncio.wait({first}, timeout=wait)
            if not first.done():
                try:
                    fresh = await _fresh_client(shard)
                except BackendUnavailableError:
                    log.info("content search: no hedge connection; the first statement runs on")
                else:
                    second_id = _query_id()
                    with ch.namespaces_tag(ns_ids):
                        second = asyncio.ensure_future(run(fresh, second_id))
                    running[second] = (fresh, second_id)
        failure: BaseException | None = None
        while running:
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                running.pop(task)
                error = task.exception()
                if error is None:
                    elapsed = time.monotonic() - started
                    answer_times(shard, kind).add(elapsed, settings.content_hedge_window)
                    return task.result()
                failure = failure or error
        assert failure is not None
        raise failure
    finally:
        if running or fresh is not None:
            _cancels.spawn(_cancel(running, fresh), name="content-search-cancel")


# -- each stage's wait --------------------------------------------------------------------


async def _gather[K, T](
    sends: Mapping[K, Awaitable[T]], until: float
) -> tuple[dict[K, T], set[K], set[K]]:
    """Each statement's answer by the monotonic time `until`, by its key in `sends`: the
    answers, the keys still waited on, whose waits are cancelled, and the keys whose
    statement failed, which the caller's coverage notes. Past `until` none is sent."""
    tasks: dict[asyncio.Future[T], K] = {asyncio.ensure_future(aw): k for k, aw in sends.items()}
    if not tasks:
        return {}, set(), set()
    left = until - time.monotonic()
    done: set[asyncio.Future[T]] = set()
    pending: set[asyncio.Future[T]] = set(tasks)
    if left > 0:
        done, pending = await asyncio.wait(tasks, timeout=left)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    answers: dict[K, T] = {}
    failed: set[K] = set()
    for task in done:
        error = task.exception()
        if error is None:
            answers[tasks[task]] = task.result()
        else:
            log.info("content search: a shard statement failed (%s)", type(error).__name__)
            failed.add(tasks[task])
    return answers, {tasks[t] for t in pending}, failed


@dataclass
class _Lost:
    """What a stage after the candidate statements lost: whether a shard's statement
    failed, and whether the deadline cut a statement or a stage; and whether the stage sent
    a statement before its cut-off, which alone makes its time a sample (`_timed`). `add`
    joins another stage's losses but not its `sent`, which stays this stage's own."""

    failed: bool = False
    cut: bool = False
    sent: bool = False

    async def wait[K, T](self, sends: Mapping[K, Awaitable[T]], until: float) -> dict[K, T]:
        """Each statement's answer by `until` (`_gather`), the others noted here: their
        part of the answer is lost."""
        self.sent = self.sent or (bool(sends) and time.monotonic() < until)
        answers, late, failed = await _gather(sends, until)
        self.failed = self.failed or bool(failed)
        self.cut = self.cut or bool(late)
        return answers

    def add(self, other: _Lost) -> None:
        """Note what `other` lost here too."""
        self.failed = self.failed or other.failed
        self.cut = self.cut or other.cut


def _cut_off(shape: str, deadline: float, later: Sequence[Stage]) -> float:
    """A stage's cut-off, set now: the deadline less the p99 of each stage of `later` over
    this process's searches of class `shape`, never sooner than `content_stage_floor_share`
    of the time left, and that floor alone while one of them is timed fewer than
    `content_hedge_min_samples` times (`content_search.cut_off`)."""
    window, least = settings.content_hedge_window, settings.content_hedge_min_samples
    aside = [
        stage_times(shape, stage).percentile(SET_ASIDE_AT, window=window, least=least)
        for stage in later
    ]
    floor = settings.content_stage_floor_share
    return domain.cut_off(time.monotonic(), deadline, aside, floor=floor)


def _timed(shape: str, stage: Stage, started: float, *, sent: bool) -> None:
    """Keep the time since `started` among the times of `stage` in searches of `shape`
    when the stage `sent` a statement before its cut-off: a stage that ran nothing says
    nothing of what it takes."""
    if sent:
        elapsed = time.monotonic() - started
        stage_times(shape, stage).add(elapsed, settings.content_hedge_window)


# -- each shard's plan --------------------------------------------------------------------

# Each slice's plan for one caller, by (shard, org_id, ns_id, model, the caller's
# principals' digest, the sources shown): its generation, raised probes and the bitmaps'
# counts, kept with the monotonic time its read started. Each candidate statement refreshes
# the counts but keeps the read's expiry, so the generation and raised probes are read again
# every TTL however often the caller searches.
# not a setting: a guard on process memory; a slice dropped from it is only read again
_slice_stats: TtlCache[
    tuple[int, int, int, str, bytes, frozenset[UUID]], tuple[float, SliceStats]
] = TtlCache(
    lambda: settings.knowledge_bm25_corpus_ttl_s,
    name="knowledge.content_slice_stats",
    maxsize=50_000,
)
type _PlanRead = tuple[int, int, int, bytes, frozenset[UUID], frozenset[tuple[int, str]]]
# The plan reads running, by (the cache's generation, shard, org_id, the caller's
# principals' digest, the sources shown, each slice missing and its model). A read started
# before a clear fills nothing, so later misses start another.
_plan_reads: SingleFlight[_PlanRead, dict[int, SliceStats]] = SingleFlight()


def _caller(scope: AccessScope) -> bytes:
    return hashlib.sha256(b"".join(sorted(scope.principals))).digest()


@dataclass
class _Shard:
    """One shard of the scope: the namespaces it holds, its slices' plans and how its
    statement reads them."""

    shard: int
    entries: list[Entry]
    stats: dict[int, SliceStats] = field(default_factory=dict)
    planned: vector_leg.Plan = field(default_factory=lambda: vector_leg.Plan([], 0))


def _by_shard(entries: Sequence[Entry]) -> dict[int, _Shard]:
    out: dict[int, _Shard] = {}
    for e in entries:
        for shard in e.shard_ids():
            out.setdefault(shard, _Shard(shard, [])).entries.append(e)
    return out


async def _slice_plans(
    s: _Shard,
    org_id: int,
    models: Mapping[int, str],
    scope: AccessScope,
    shown: frozenset[UUID],
    *,
    max_age_s: float,
) -> dict[int, SliceStats]:
    """The plan of each slice of `models` (ns_id to its serving model) on `s` for the
    caller: kept entries, and one statement for the slices missing, shared with the other
    searches that miss the same slices for the same caller while it runs and is younger than
    `max_age_s`."""
    caller = _caller(scope)
    found: dict[int, SliceStats] = {}
    for ns, model in models.items():
        kept = _slice_stats.get((s.shard, org_id, ns, model, caller, shown))
        if kept is not None:
            found[ns] = kept[1]
    missing = {ns: m for ns, m in models.items() if ns not in found}
    if missing:
        key = (_slice_stats.generation, s.shard, org_id, caller, shown, frozenset(missing.items()))
        read = functools.partial(_read_plans, s.shard, org_id, missing, scope, shown)
        found |= await _plan_reads.run(
            key, read, context=background.shared_load_context(), max_age_s=max_age_s
        )
    return found


async def _read_plans(
    shard: int, org_id: int, models: Mapping[int, str], scope: AccessScope, shown: frozenset[UUID]
) -> dict[int, SliceStats]:
    """The plans of the slices of `models` on `shard` for the caller, in one statement,
    kept for the caller's next search."""
    generation, caller = _slice_stats.generation, _caller(scope)
    started = time.monotonic()
    client = await content_directory.search_client(shard)
    with ch.namespaces_tag(models.keys()):
        read = await vector_codes.slice_stats(client, org_id, models, scope, shown=shown)
    for ns, stats in read.items():
        key = (shard, org_id, ns, stats.model, caller, shown)
        _slice_stats.put(key, (started, stats), started=started, generation=generation)
    return read


def _refresh(
    s: _Shard, org_id: int, answer: ShardAnswer, scope: AccessScope, shown: frozenset[UUID]
) -> None:
    """Keep the bitmaps' counts the candidate statement read in each slice's kept plan,
    until the read of that plan expires."""
    caller = _caller(scope)
    for ns, (readable, rows) in answer.counted.items():
        if (old := s.stats.get(ns)) is None:
            continue
        key = (s.shard, org_id, ns, old.model, caller, shown)
        if (kept := _slice_stats.get(key)) is not None:
            read_at, plan = kept
            fresh = dataclasses.replace(plan, readable=readable, rows=rows)
            _slice_stats.put(key, (read_at, fresh), started=read_at)


def _readable_shares(plans: Iterable[Mapping[int, SliceStats]]) -> dict[int, float]:
    """The caller's readable share of each namespace's code rows as its slices' bitmaps
    count them; a namespace they count no row of is left out."""
    rows: Counter[int] = Counter()
    readable: Counter[int] = Counter()
    for read in plans:
        for ns, st in read.items():
            rows[ns] += st.rows
            readable[ns] += st.readable
    return {ns: min(1.0, readable[ns] / n) for ns, n in rows.items() if n}


async def _org_arm(
    org_id: int, shards: Mapping[int, _Shard], vectors: Mapping[str, LegQuery], until: float
) -> None:
    """A whole-org search whose slices serve one model reads the org's lists on each shard
    where the org's set covers every namespace it reads (`org_lists.search_lists`): one
    scan of the lists it picks, in the same candidate statement. Every other shard, and
    every shard when no set serves the search, reads its slices' own lists."""
    stats = [st for s in shards.values() for st in s.stats.values()]
    models = {st.model for st in stats}
    if len(models) != 1:
        return
    (model,) = models
    rows, readable = sum(st.rows for st in stats), sum(st.readable for st in stats)
    try:
        found = await asyncio.wait_for(
            org_lists.search_lists(
                org_id,
                model,
                vectors[model].vector,
                readable_rows=readable,
                share=min(1.0, readable / rows) if rows else 1.0,
            ),
            max(0.0, until - time.monotonic()),
        )
    except Exception as e:  # noqa: BLE001 — the slices' own lists answer without the org's
        log.info("content search: the org's lists were not read (%s)", type(e).__name__)
        return
    if found is None:
        return
    lists, covered = found
    for shard, s in shards.items():
        if s.stats and all((shard, ns_id) in covered for ns_id in s.stats):
            s.planned = dataclasses.replace(s.planned, org_lists=lists)


# -- the candidate statements -------------------------------------------------------------


@dataclass
class _Round:
    """What one pass of candidate statements found: each answering shard's answer and the
    namespaces of it its `placement` rows serve; the shards the cut-off left unanswered and
    those whose plan or statement failed; whether the cut-off passed an embed or a shard's
    plan; the error that left the scope's term statistics unread, a TimeoutError when the
    read ran past the cut-off, so no shard was sent the lexical leg; the namespaces left
    out; whether a namespace moved; and the namespaces whose slice on a planned shard
    counts chunks without a vector under its serving model."""

    answers: dict[int, ShardAnswer] = field(default_factory=dict)
    served: dict[int, set[int]] = field(default_factory=dict)
    late: set[int] = field(default_factory=set)
    failed: set[int] = field(default_factory=set)
    cut: bool = False
    stats_error: Exception | None = None
    left_out: set[str] = field(default_factory=set)
    moved: bool = False
    unembedded: set[int] = field(default_factory=set)

    @property
    def stats_late(self) -> bool:
        return isinstance(self.stats_error, TimeoutError)


def _served(
    s: _Shard, answer: ShardAnswer, found: _Round, *, last: bool, follow_up: bool = False
) -> set[int]:
    """The namespaces of `s` whose shard's `placement` row in `answer` it serves, as
    `content_placement.verdict` decides: a `restoring` one is left out, and a moved one,
    or a dropping one on the first pass (`last` False), reads the directory again. A
    follow-up's moved one is left out too: the search reads the directory no more."""
    keep: set[int] = set()
    for e in s.entries:
        verdict = content_placement.verdict(e, answer.placed.get(e.ns_id))
        if verdict is Verdict.READ:
            keep.add(e.ns_id)
        elif verdict is Verdict.LEFT_OUT or (verdict is Verdict.MOVED and follow_up):
            found.left_out.add(e.namespace)
        elif verdict is Verdict.MOVED or (verdict is Verdict.DROPPING and not last):
            found.moved = True
    return keep


# A shard's candidate statement: its text, its values and the settings it runs with beside
# the candidate settings (`store.candidate_sql`).
_Built = tuple[str, dict[str, Any], dict[str, Any]]


def _statement(
    s: _Shard,
    org_id: int,
    scope: AccessScope,
    vectors: Mapping[str, LegQuery],
    plan: LexicalPlan,
    *,
    keep: int,
    lexical: int,
    shown: frozenset[UUID],
    after: Candidate | None = None,
    synonyms: Synonyms | None = None,
    room: int = 0,
) -> _Built:
    """`s`'s candidate statement of `plan`: a follow-up (`after`) reads the vector leg
    alone. The glossary leg's `synonyms` join its lexical leg, which returns at most `room`
    passages the names alone found. Of a namespace spread over shards, it reads the
    documents whose buckets `s` holds."""
    return store.candidate_sql(
        org_id,
        [e.ns_id for e in s.entries],
        s.planned.slices,
        vectors,
        scope,
        plan.reads,
        plan.summed.idfs,
        plan.summed.avgdl,
        keep=keep,
        lexical=lexical,
        coarse=s.planned.coarse,
        shown=shown,
        after=after,
        synonyms=synonyms,
        room=room,
        org_lists=s.planned.org_lists,
        owned=content_directory.owned_keys(s.entries, s.shard),
        pair_reads=plan.pair_reads,
        rarer_idfs=plan.rarer_idfs,
        n=plan.summed.n,
        pair_chunks=plan.pair_chunks.get(s.shard, {}),
    )


def _run_settings(run_with: Mapping[str, Any], query_id: str) -> dict[str, Any]:
    """The settings a candidate statement runs with as `query_id`: the candidate settings
    and the statement's own (`run_with`)."""
    out = store.candidate_settings(
        threads=settings.content_candidate_threads,
        min_rows=int(settings.vector_scan_concurrent_read_min_rows),
        query_id=query_id,
    )
    out.update(run_with)
    return out


def _sizes(statement: _Built) -> store.Sizes:
    """The sizes ClickHouse limits of `statement` (`store.statement_sizes`)."""
    sql, params, run_with = statement
    # "-" stands for the query id each hedge sends, so that its field is counted.
    return store.statement_sizes(sql, params, _run_settings(run_with, "-"))


def _fitted(
    plan: LexicalPlan,
    held: Mapping[int, Sequence[int]],
    build: Callable[[int, LexicalPlan], _Built],
    replan: Callable[[Collection[int]], LexicalPlan],
    synonyms: Synonyms | None,
) -> tuple[LexicalPlan, dict[int, _Built]]:
    """`plan` and the candidate statement `build` makes of it for each shard of `held` (its
    namespaces, by shard), by shard, within the limits ClickHouse enforces on what it is
    sent (`store.Sizes`), with the glossary leg's `synonyms`. While a statement passes one,
    the words the statements hold with no pair read are counted (`_fit`), and `replan` makes
    the plan again with the others dropped as words past the cap are; its pair reads stay
    when they fit beside them, as they take what the words leave. A shard whose statement
    passes a limit with no word read, or whose vector leg alone the plan found past its
    syntax budget (`LexicalPlan.lost`), is sent none and has no statement here, and so is
    one that cannot hold the lexical leg with no word read, once the others read words."""
    sent = [s for s in sorted(held) if s not in plan.lost]
    built = {s: build(s, plan) for s in sent}
    sized = {s: _sizes(st) for s, st in built.items()}
    over = {s: limit for s, size in sized.items() if (limit := size.passed())}
    if not over:
        return plan, built
    if not plan.kept:
        return plan, {s: st for s, st in built.items() if s not in over}
    # The statements of every word with no pair read: those built, when the plan has none.
    words = content_postings.unpaired(plan, plan.kept) if plan.pair_reads else plan
    full = {s: built[s] if words is plan else build(s, words) for s in over}
    measured = {s: sized[s] if words is plan else _sizes(full[s]) for s in over}
    kept, crowded, limit = _fit(plan, held, full, measured, synonyms, others=len(sent) > len(over))
    known: dict[int, tuple[_Built, store.Sizes]] = {}
    if len(kept) < len(plan.kept):
        fitted = dataclasses.replace(replan(kept), bound=plan.bound or limit)
    elif crowded == over.keys():
        # Only the shards that hold no lexical leg pass: the others hold the plan.
        fitted = plan
        known = {s: (built[s], sized[s]) for s in sent}
    else:
        # Only the pair reads passed a limit.
        fitted = words
        known = {s: (full[s], measured[s]) for s in over}
    if fitted.reads:
        sent = [s for s in sent if s not in crowded]
    statements, passing = _built(fitted, sent, build, known)
    if passing and fitted.pair_reads:
        fitted = content_postings.unpaired(fitted, fitted.kept)
        statements, passing = _built(fitted, sent, build, {})
    # `_fit` counts no word at less than it adds, but for the parts of a statement it does
    # not count, which it holds at their size with every word: should one still grow past a
    # limit, the commonest word kept is dropped until none passes.
    while passing and fitted.kept:
        fewer = content_postings.unpaired(fitted, fitted.kept[:-1])
        fitted = dataclasses.replace(fewer, bound=fitted.bound or next(iter(passing.values())))
        statements, passing = _built(fitted, sent, build, {})
    return fitted, {s: st for s, st in statements.items() if s not in passing}


def _built(
    plan: LexicalPlan,
    shards: Iterable[int],
    build: Callable[[int, LexicalPlan], _Built],
    known: Mapping[int, tuple[_Built, store.Sizes]],
) -> tuple[dict[int, _Built], dict[int, str]]:
    """The statement `build` makes of `plan` for each of `shards`, those of `known` as built
    and measured already, and the limit each that passes one passes first."""
    statements: dict[int, _Built] = {}
    passing: dict[int, str] = {}
    for s in shards:
        if s in known:
            statement, size = known[s]
        else:
            statement = build(s, plan)
            size = _sizes(statement)
        statements[s] = statement
        if limit := size.passed():
            passing[s] = limit
    return statements, passing


def _fit(
    plan: LexicalPlan,
    held: Mapping[int, Sequence[int]],
    full: Mapping[int, _Built],
    measured: Mapping[int, store.Sizes],
    synonyms: Synonyms | None,
    *,
    others: bool,
) -> tuple[list[int], set[int], str]:
    """The words of `plan`, rarest first, that the statement of each shard of `full` holds
    with no pair read within the limits ClickHouse enforces, the shards of `full` that
    cannot hold the lexical leg with no word read, and the limit that left out a word first.
    `full` is each one's statement of every word, whose sizes are `measured`, and `held` its
    namespaces, by shard. A word's part of a statement is counted from its reads
    (`store.WordSizes`), the rest is the measured statement's less its words' part
    (`store.words_part`), so no statement is built a word. As the plan admits them, a word
    that does not fit is dropped and the commoner ones are still tried. With no shard that
    holds the lexical leg, and none besides them (`others`), it keeps no word."""
    shards: dict[int, list[int]] = {}
    for s in full:
        for ns in held[s]:
            shards.setdefault(ns, []).append(s)
    reads: dict[int, dict[int, list[TermRead]]] = {s: {} for s in full}
    for r in plan.word_reads:
        for s in shards.get(r.ns_id, ()):
            reads[s].setdefault(r.term, []).append(r)
    rest: dict[int, store.Sizes] = {}
    sizes: dict[int, store.WordSizes] = {}
    counts: dict[int, store.WordCounts] = {}
    crowded: dict[int, str] = {}
    for s, (_, params, _) in full.items():
        rest[s] = measured[s].less(store.words_part(held[s], params, measured[s]))
        sizes[s] = store.WordSizes(held[s], plan.summed.idfs, synonyms)
        counts[s] = sizes[s].bare()
        if limit := rest[s].plus(sizes[s].sizes(counts[s])).passed():
            crowded[s] = limit
    fits = [s for s in full if s not in crowded]
    if not fits and not others:
        return [], set(crowded), next(iter(crowded.values()))
    parts = {s: {w: sizes[s].part(reads[s].get(w, ())) for w in plan.kept} for s in fits}
    kept: list[int] = []
    first = ""
    for w in plan.kept:
        grown = {s: sizes[s].grown(counts[s], parts[s][w]) for s in fits}
        limits = [rest[s].plus(sizes[s].sizes(g)).passed() for s, g in grown.items()]
        if not any(limits):
            kept.append(w)
            counts.update(grown)
        elif not first:
            first = next(limit for limit in limits if limit)
    return kept, set(crowded), first


def _send(
    s: _Shard, org_id: int, statement: _Built, *, kind: str = CANDIDATES
) -> Awaitable[ShardAnswer]:
    """`s`'s candidate `statement`, hedged as `kind`: a follow-up is timed apart, as it
    reads the vector leg alone."""
    sql, params, run_with = statement

    def run(client: ch.ContentShardClient, query_id: str) -> Awaitable[ShardAnswer]:
        sent = _run_settings(run_with, query_id)
        return store.candidates(client, s.shard, org_id, sql, params, sent)

    return hedged(s.shard, kind, run, [e.ns_id for e in s.entries])


@dataclass
class _Scope:
    """A search's resolved scope: its namespaces' rows, its access scope, its shards, the
    lexical leg's plan, its class, the search's deadline, the class's budget after it
    started, and the glossary leg's names, None when they add nothing."""

    entries: list[Entry]
    access: AccessScope
    shards: dict[int, _Shard]
    plan: LexicalPlan
    shape: str
    deadline: float
    synonyms: Synonyms | None = None


def _follow_up(
    s: _Shard,
    org_id: int,
    scope: _Scope,
    vectors: Mapping[str, LegQuery],
    after: Candidate | None,
    *,
    keep: int,
    shown: frozenset[UUID],
) -> Awaitable[ShardAnswer]:
    """`s`'s follow-up statement of `scope`, of the vector leg alone past `after`, hedged
    as a follow-up."""
    statement = _statement(
        s, org_id, scope.access, vectors, scope.plan, keep=keep, lexical=0, shown=shown, after=after
    )
    return _send(s, org_id, statement, kind=FOLLOW_UP)


async def _resolve(
    org: str,
    namespaces: Sequence[str],
    principals: frozenset[bytes],
    *,
    audience: Collection[str],
    strict: bool,
) -> tuple[list[Entry], AccessScope, tuple[str, ...]]:
    """The scope's readable rows, its access scope and the namespaces left out."""
    resolution = await content_directory.resolve(org, namespaces)
    asked = {name: e.ns_id for name, e in resolution.placed.items()}
    scope = await access_scope.shard_scope(org, asked, principals, audience=audience, strict=strict)
    entries = [e for e in resolution.placed.values() if e.ns_id in scope.terms]
    return entries, scope, resolution.left_out


async def _query_vectors(
    query: str, models: Collection[str], until: float, reads: Reads
) -> tuple[dict[str, LegQuery], bool]:
    """The query's vector under each of `models`, embedded at once by the monotonic time
    `until` for a search reading `reads` with them, and whether an embed was still waited
    on then. A model whose embed failed as a call the answer can do without, or did not
    answer by `until`, has none, and its slices' vector leg is lost; their lexical leg
    still runs."""
    embeds = {
        m: asyncio.ensure_future(content_embedding.documents_vector(query, m, reads=reads))
        for m in models
    }
    if not embeds:
        return {}, False
    _, late = await asyncio.wait(embeds.values(), timeout=max(until - time.monotonic(), 0.0))
    for task in late:
        task.cancel()
    await asyncio.gather(*late, return_exceptions=True)
    found = {m: t.result() for m, t in embeds.items() if t not in late}
    return {m: vector_codes.leg_query(v) for m, v in found.items() if v}, bool(late)


async def _read_stats(
    org_id: int, entries: Collection[Entry], terms: Sequence[int], until: float, *, max_age_s: float
) -> ScopeStats:
    """The scope's statistics of `terms` (`content_bm25.scope_stats`, joining a read younger
    than `max_age_s`), read by the monotonic time `until`: TimeoutError past it. A read
    still running then runs on and fills the cache."""
    async with asyncio.timeout(max(until - time.monotonic(), 0.0)):
        slices = content_bm25.slices(entries)
        return await content_bm25.scope_stats(org_id, slices, terms, max_age_s=max_age_s)


async def _term_stats(
    org_id: int,
    entries: Collection[Entry],
    terms: Sequence[int],
    until: float,
    found: _Round,
    *,
    max_age_s: float,
) -> ScopeStats | None:
    """The scope's term statistics read by the monotonic time `until` (`_read_stats`). None
    for a query of no terms, whose lexical leg reads nothing, and, noted in `found`, when
    the read failed or was still running then: the lexical leg then has no plan, and each
    shard is sent its vector leg alone."""
    if not terms:
        return None
    try:
        return await _read_stats(org_id, entries, terms, until, max_age_s=max_age_s)
    except Exception as e:  # noqa: BLE001 — the vector leg answers without the statistics
        log.info("content search: the term statistics were not read (%s)", type(e).__name__)
        found.stats_error = e
    return None


async def _statistics(
    org_id: int,
    entries: Collection[Entry],
    terms: Sequence[int],
    match: Match | None,
    embedding: asyncio.Future[Any],
    until: float,
    found: _Round,
    *,
    max_age_s: float,
) -> tuple[Synonyms | None, ScopeStats | None]:
    """The glossary leg's names and the scope's term statistics. The query's terms are read
    at once (`_term_stats`), beside the match, which settles beside the query's embeds
    (`embedding`); the words the names add are read once it has. The names are withheld
    (`Match.withhold`) when either read fails or is not done by `until`: the lexical leg
    then keeps the query's terms, or has none."""
    reading = _term_stats(org_id, entries, terms, until, found, max_age_s=max_age_s)
    if match is None:
        return None, await reading
    stats, leg = await asyncio.gather(reading, content_glossary.settle(match, embedding, until))
    if leg is None:
        return None, stats
    if found.stats_error is not None:
        # No shard is sent a lexical leg for the names to join.
        match.withhold(found.stats_error)
        return None, None
    words = [t for t in leg.terms() if t not in terms]
    if not words:
        return leg, stats
    try:
        more = await _read_stats(org_id, entries, words, until, max_age_s=max_age_s)
    except Exception as e:  # noqa: BLE001 — the query's own terms answer without the names
        match.withhold(e)
        return None, stats
    if stats is None:
        return leg, more
    return leg, dataclasses.replace(stats, terms={**more.terms, **stats.terms})


def _lexical_plan(
    stats: ScopeStats,
    terms: Sequence[int],
    pairs: Sequence[QueryPair],
    leg: Synonyms | None,
    shares: Mapping[int, float],
    access: AccessScope,
    only: Collection[int] | None = None,
) -> LexicalPlan:
    """The lexical leg's plan from the scope's term statistics and the query's `pairs`, for
    a reader of `shares[ns]` of each namespace, within each shard's syntax budget with the
    bitmaps of `access`, reading only the terms of `only` when given: with the glossary
    leg's names, each term it reads is read as a query term is, and the terms it scores
    take the leg's IDFs (`content_glossary.summed`)."""
    withholding = {ns for ns in stats.namespaces if access.withheld_sources(ns)}
    words = terms if leg is None else leg.terms()
    plan = content_bm25.lexical_plan(
        stats, words, shares, pairs, withholding=withholding, only=only
    )
    if leg is None:
        return plan
    return dataclasses.replace(plan, summed=glossary_domain.summed(plan.summed, stats, leg))


def _unplanned(only: Collection[int] | None) -> LexicalPlan:
    """The lexical plan of a search that read no term statistics: it reads no word."""
    return _NO_LEXICAL


def _planner(
    stats: ScopeStats | None,
    terms: Sequence[int],
    query: str,
    leg: Synonyms | None,
    plans: Mapping[int, Mapping[int, SliceStats]],
    access: AccessScope,
) -> Callable[[Collection[int] | None], LexicalPlan]:
    """What makes the lexical leg's plan of `query` from the scope's term statistics and
    its shards' slice `plans`, reading only the terms given unless None (`_lexical_plan`),
    or one reading no word when the search read no statistics."""
    if stats is None:
        return _unplanned
    shares = _readable_shares(plans.values())
    pairs = content_bm25.query_pairs(query)
    return functools.partial(_lexical_plan, stats, terms, pairs, leg, shares, access)


def completion_count(entries: Collection[Entry]) -> int:
    """C for a scope of `entries`, by the same count as its class (`scope_class`)."""
    return domain.completion_count(
        len(entries),
        one=settings.knowledge_content_lexical_completion_one_namespace,
        more=settings.knowledge_content_lexical_completion_more_namespaces,
    )


def fusion_depth(limit: int) -> int:
    """How many of each leg's best a search for a page of `limit` fuses: the setting's, or
    what main's search fuses (`search_legs.fused_rows`) when that is more. Each leg fuses at
    most what it holds: the vector leg its rescored candidates, at most
    `content_rescore_limit`, and the lexical leg its C completed ones."""
    return max(settings.knowledge_content_fusion_depth, fused_rows(limit))


def _candidates_cut(shape: str, deadline: float, shards: Collection[int], *, early: bool) -> float:
    """When the candidate stage stops waiting for `shards`: at its cut-off (`_cut_off`), or
    for an early page once every shard passed its own p95."""
    cut = _cut_off(shape, deadline, (Stage.RESCORING, Stage.PAGE))
    if not early:
        return cut
    waits = [w for shard in shards if (w := _percentile(shard, CANDIDATES, HEDGE_AT)) is not None]
    # A shard not timed yet is waited for until the cut-off, which times it.
    if waits and len(waits) == len(shards):
        return min(cut, time.monotonic() + max(waits))
    return cut


async def _candidates(
    org: str,
    namespaces: Sequence[str],
    principals: frozenset[bytes],
    query: str,
    terms: Sequence[int],
    vectors: dict[str, LegQuery],
    *,
    audience: Collection[str],
    strict: bool,
    shown: frozenset[UUID],
    whole_org: bool,
    early: bool,
    started: float,
    last: bool,
    match: Match | None = None,
    room: int = 0,
) -> tuple[_Scope, _Round]:
    """Resolve the scope, set its class's deadline after `started`, embed the query, read
    its term statistics and plan each shard's statement by their cut-off, and send the
    statements, one to each shard planned, all at once, waiting until every one answered or
    the cut-off (`_cut_off`), or for an early page once every shard passed its own p95. A
    shard whose plan failed or was not read by its cut-off is sent none, and so is one whose
    statement passes a limit with no word read (`_fitted`). `vectors` keeps the query's
    vector under each model for a second pass. The glossary leg's `match` settles beside the
    embeds (`_statistics`), and its names join each statement's lexical leg, at most `room`
    passages they alone found a shard."""
    entries, access, left_out = await _resolve(
        org, namespaces, principals, audience=audience, strict=strict
    )
    shape = scope_class(len(entries), whole_org=whole_org)
    note_budget_shape(shape)
    budget = budget_s(shape)
    deadline = started + budget
    shared_age = settings.content_shared_read_budgets * budget
    found = _Round(left_out=set(left_out))
    if not entries:
        return _Scope([], access, {}, _NO_LEXICAL, shape, deadline), found
    org_id = entries[0].org_id
    shards = _by_shard(entries)
    ready = _cut_off(shape, deadline, (Stage.CANDIDATES, Stage.RESCORING, Stage.PAGE))
    models = {e.models[0] for e in entries if e.models} - vectors.keys()

    async def slice_plans(s: _Shard) -> dict[int, SliceStats]:
        served = {e.ns_id: e.models[0] for e in s.entries if e.models}
        if not served:
            return {}
        return await _slice_plans(s, org_id, served, access, shown, max_age_s=shared_age)

    # The plans are read beside the embeds, so each slice's model is planned: a slice whose
    # model has no vector by the cut-off is then left out of its shard's statement.
    reads = Reads.of(org, (e.namespace for e in entries))
    embedding = asyncio.ensure_future(_query_vectors(query, models, ready, reads))
    (embedded, embed_late), (leg, stats), (plans, plan_late, plan_failed) = await asyncio.gather(
        embedding,
        _statistics(org_id, entries, terms, match, embedding, ready, found, max_age_s=shared_age),
        _gather({shard: slice_plans(s) for shard, s in shards.items()}, ready),
    )
    vectors.update(embedded)
    found.cut = embed_late or bool(plan_late)
    for shard, read in plans.items():
        shards[shard].stats = {ns: st for ns, st in read.items() if st.model in vectors}
        found.unembedded |= {ns for ns, st in read.items() if st.unembedded > 0}
    make_plan = _planner(stats, terms, query, leg, plans, access)
    # Off the event loop: a whole org's plan takes tens of milliseconds, a read a (namespace,
    # term).
    plan = await asyncio.to_thread(make_plan, None)
    slice_count = sum(len(s.stats) for s in shards.values())
    for s in shards.values():
        s.planned = vector_leg.plan(s.stats, slice_count=slice_count)
    if whole_org:
        await _org_arm(org_id, shards, vectors, ready)
    keep, lexical = vector_leg.keep(len(shards)), completion_count(entries)

    def statement(shard: int, planned: LexicalPlan) -> _Built:
        return _statement(
            shards[shard],
            org_id,
            access,
            vectors,
            planned,
            keep=keep,
            lexical=lexical,
            shown=shown,
            synonyms=leg,
            room=room,
        )

    # Off the event loop too: a statement past a limit is built again with fewer words.
    held = {shard: [e.ns_id for e in shards[shard].entries] for shard in plans}
    plan, statements = await asyncio.to_thread(_fitted, plan, held, statement, make_plan, leg)
    if stats is not None:
        request_work.note_lexical_words_dropped(plan.dropped, plan.bound)
    stage_started = time.monotonic()
    sends = {shard: _send(shards[shard], org_id, st) for shard, st in statements.items()}
    cut = _candidates_cut(shape, deadline, sends.keys(), early=early)
    sent = bool(sends) and time.monotonic() < cut
    answers, late, failed = await _gather(sends, cut)
    # A shard sent no statement, as it passes a limit with no word read, is lost as one the
    # cut-off left unanswered.
    found.late = late | (plans.keys() - statements.keys())
    _timed(shape, Stage.CANDIDATES, stage_started, sent=sent)
    found.failed = plan_failed | failed
    for shard, a in answers.items():
        s = shards[shard]
        _refresh(s, org_id, a, access, shown)
        found.answers[shard] = a
        found.served[shard] = _served(s, a, found, last=last)
    return _Scope(entries, access, shards, plan, shape, deadline, leg), found


# -- completion ---------------------------------------------------------------------------


async def _complete(
    org_id: int,
    hits: Sequence[tuple[int, Hit]],
    plan: LexicalPlan,
    lost: _Lost,
    until: float,
    synonyms: Synonyms | None = None,
) -> list[domain.Completed]:
    """The best C lexical candidates (`hits`, with their shards) scored over every query
    term from their `chunk_terms` rows, with the glossary leg's `synonyms`: one keyed
    statement a shard holding any of them, all at once, by `until`. A candidate whose row is
    gone, its version erased, is left out, and so is each one of a shard whose statement
    failed or was cut (`lost`)."""
    by_shard: dict[int, list[Hit]] = {}
    for shard, h in hits:
        by_shard.setdefault(shard, []).append(h)
    summed = plan.summed

    async def one(shard: int, part: list[Hit]) -> list[domain.Completed]:
        rows = await hedged(
            shard,
            COMPLETION,
            lambda client, qid: store.completion(client, org_id, part, qid),
            {h.ns_id for h in part},
        )
        found: dict[tuple[int, int, int, int], tuple[bytes, dict[str, Any]]] = {}
        for row in rows:
            key = bytes.fromhex(str(row["doc_key_hex"]))
            key8 = content_postings.doc_key8(key)
            found[int(row["ns_id"]), key8, int(row["content_version"]), int(row["chunk"])] = (
                key,
                row,
            )
        out = []
        for h in part:
            hit = found.get((h.ns_id, h.doc_key8, h.content_version, h.chunk))
            if hit is not None:
                doc_key, r = hit
                out.append(
                    domain.complete(
                        h,
                        shard,
                        doc_key,
                        r["terms"],
                        r["tfs"],
                        int(r["chunk_length"]),
                        idfs=summed.idfs,
                        avgdl=summed.avgdl,
                        synonyms=synonyms,
                    )
                )
        return out

    parts = await lost.wait({s: one(s, p) for s, p in sorted(by_shard.items())}, until)
    return [c for _, part in sorted(parts.items()) for c in part]


# -- the exact-key leg ---------------------------------------------------------------------

type _SpeakerRead = asyncio.Task[content_seal.SpeakerKey | None]


@contextlib.asynccontextmanager
async def _speaker_read(org: str, keys: Sequence[str]) -> AsyncIterator[_SpeakerRead | None]:
    """The org's speaker key read for the exact-key leg, running until the block exits, or
    None when the search names no key. It starts with the search, as it depends on the org
    alone, so the leg seldom waits for it."""
    if not keys:
        yield None
        return

    async def read() -> content_seal.SpeakerKey | None:
        async with pg.connection() as conn:
            return await source_keys.speaker_key(conn, org)

    task = asyncio.ensure_future(read())
    try:
        yield task
    finally:
        task.cancel()
        if task.done() and not task.cancelled():
            task.exception()  # seen, so asyncio does not log a failure the leg never needed


async def _key_hmacs(
    speaker: _SpeakerRead, keys: Sequence[str], lost: _Lost, until: float
) -> dict[str, str]:
    """Each of the query's `keys` by its HMAC as a shard keeps a chunk's
    (`content_seal.lookup_key_hmacs`), in the query's order, under the org's key `speaker`
    reads: none when the read is not done by `until`, which `lost` notes, and none for an
    org with no key, of which no shard holds a keyed chunk."""
    left = until - time.monotonic()
    if not speaker.done() and left > 0:
        await asyncio.wait([speaker], timeout=left)
    if not speaker.done():
        lost.cut = True
        return {}
    key = speaker.result()
    if key is None:
        return {}
    return dict(zip(content_seal.lookup_key_hmacs(key, keys), keys, strict=True))


def _key_models(
    scope: _Scope, found: _Round, vectors: Mapping[str, LegQuery]
) -> dict[int, dict[int, str]]:
    """Each shard's namespaces the leg reads, with their serving models: those its answered
    candidate statement serves whose serving model embedded the query, as the cell's leg
    reads embedded chunks alone."""
    out: dict[int, dict[int, str]] = {}
    for shard, served in found.served.items():
        models = {
            e.ns_id: e.models[0]
            for e in scope.shards[shard].entries
            if e.ns_id in served and e.models and e.models[0] in vectors
        }
        if models:
            out[shard] = models
    return out


def _key_row(shard: int, row: Mapping[str, Any], hmacs: Mapping[str, str]) -> domain.Keyed:
    """A row of the leg's statements: the query's keys it holds, of the HMACs it returned,
    and the distance its `score` gives, when it returned one."""
    held = set(row["matched"])
    matched = tuple(key for hmac, key in hmacs.items() if hmac in held)
    distance = 1.0 - float(row["score"]) if "score" in row else math.inf
    hidden, passage = bool(row["hidden"]), int(row["hidden_passage"])
    return domain.Keyed(shard, _key_of(row), matched, hidden, passage, distance)


async def _key_distances(
    org_id: int,
    rows: Sequence[domain.Keyed],
    reads: Mapping[int, KeyRead],
    vectors: Mapping[str, LegQuery],
    lost: _Lost,
    until: float,
) -> list[domain.Keyed]:
    """`rows` with their exact distances, from their vectors' scores read by key as
    rescoring reads them (`vector_codes.rescore`): one statement a shard holding any, all at
    once, by `until`. A row whose vector is gone, or whose shard's statement failed or was
    cut (`lost`), keeps its infinite distance."""
    by_shard: dict[int, list[Candidate]] = {}
    for r in rows:
        ns, doc, version, chunk = r.key
        model = reads[r.shard].models[ns]
        by_shard.setdefault(r.shard, []).append(
            Candidate(r.shard, ns, model, doc, version, chunk, 0)
        )

    async def one(shard: int, part: list[Candidate]) -> list[Rescored]:
        return await hedged(
            shard,
            RESCORE,
            lambda client, qid: vector_codes.rescore(client, org_id, part, vectors, query_id=qid),
            {c.ns_id for c in part},
        )

    answers = await lost.wait({s: one(s, p) for s, p in sorted(by_shard.items())}, until)
    scores = {r.candidate.key: r.score for part in answers.values() for r in part}
    return [
        dataclasses.replace(r, distance=1.0 - scores[r.key]) if r.key in scores else r for r in rows
    ]


async def _key_group(
    org_id: int,
    reads: Mapping[int, KeyRead],
    hmacs: Mapping[str, str],
    vectors: Mapping[str, LegQuery],
    plan: ranked_page.Plan,
    top_k: int,
    lost: _Lost,
    until: float,
) -> list[domain.Keyed]:
    """The nearest rows of the tie group at the page's cut that runs past the ranked rows,
    `plan.places` of each shard of `reads` (`store.keys_group_sql`), with their distances,
    all at once, by `until`. A shard whose statement failed or was cut loses its rows
    (`lost`)."""
    # Main's group statement rescores KEYS_GROUP_SHORTLIST rows for each row of the leg's
    # page. A shard scores as many, the group's first by key, as it keeps no code it can
    # read by chunk key.
    scored = int(KEYS_GROUP_SHORTLIST * top_k)

    async def one(shard: int, read: KeyRead) -> list[domain.Keyed]:
        sql, params, run_with = store.keys_group_sql(
            org_id, read, vectors, matched_n=plan.bits, places=plan.places, scored=scored
        )
        rows = await hedged(
            shard,
            KEY_GROUP,
            lambda client, qid: store.key_rows(client, sql, params, qid, run_with),
            read.models.keys(),
        )
        return [_key_row(shard, r, hmacs) for r in rows]

    answers = await lost.wait({s: one(s, r) for s, r in sorted(reads.items())}, until)
    return [r for part in answers.values() for r in part]


async def _keys_leg(
    scope: _Scope,
    found: _Round,
    keys: Sequence[str],
    speaker: _SpeakerRead | None,
    vectors: Mapping[str, LegQuery],
    check: HeadCheck,
    shown: frozenset[UUID],
    limit: int,
    lost: _Lost,
    until: float,
) -> list[domain.Keyed]:
    """The exact-key leg's page (docs/architecture/content-shards.md#the-exact-key-leg), in
    main's window, order and cut (`lexical_leg.keys_page`), under the org's key `speaker`
    reads (None: the search names no key, and the leg sends nothing). Each statement answers
    by `until` or loses its part (`lost`)."""
    served = _key_models(scope, found, vectors)
    if speaker is None or not served:
        return []
    hmacs = await _key_hmacs(speaker, keys, lost, until)
    if not hmacs:
        return []
    reads = {
        shard: KeyRead(
            models,
            list(hmacs),
            scope.access,
            check,
            content_directory.owned_keys(scope.shards[shard].entries, shard),
            shown,
        )
        for shard, models in served.items()
    }
    top_k = fused_rows(limit)
    window = PAGES_RANKED * top_k
    org_id = scope.entries[0].org_id

    async def ranked(shard: int, read: KeyRead) -> list[domain.Keyed]:
        sql, params = store.keys_ranked_sql(org_id, read, window=window)
        rows = await hedged(
            shard,
            KEYS,
            lambda client, qid: store.key_rows(client, sql, params, qid),
            read.models.keys(),
        )
        return [_key_row(shard, r, hmacs) for r in rows]

    answers = await lost.wait({s: ranked(s, r) for s, r in sorted(reads.items())}, until)
    ranking = domain.keys_ranked((r for part in answers.values() for r in part), window)
    plan = ranked_page.plan([len(r.matched) for r in ranking], top_k=top_k, window=window)
    head = ranking[: plan.head]
    if plan.resolution == "shortlist":
        # A shard that ranked fewer rows than the window and none of the group holds none.
        more = {
            s: reads[s]
            for s, part in answers.items()
            if len(part) >= window or any(len(r.matched) == plan.bits for r in part)
        }
        rows, group = await asyncio.gather(
            _key_distances(org_id, head, reads, vectors, lost, until),
            _key_group(org_id, more, hmacs, vectors, plan, top_k, lost, until),
        )
        return domain.keys_page(rows, group, plan.places)
    tied = ranking[plan.start : plan.end] if plan.resolution == "rows" else []
    rows = await _key_distances(org_id, [*head, *tied], reads, vectors, lost, until)
    return domain.keys_page(rows[: len(head)], rows[len(head) :], plan.places)


# -- the page -----------------------------------------------------------------------------


@dataclass
class _Checked:
    """A candidate the head check passed: its shard, its head's columns and its segments'
    rows (none yet for a margin candidate)."""

    shard: int
    head: Mapping[str, Any]
    segments: list[Any]


def _page_keys(batch: Sequence[Fused], wanted: int) -> dict[int, list[PageKey]]:
    """`batch` by shard, the first `wanted` marked for their segments."""
    out: dict[int, list[PageKey]] = {}
    for i, f in enumerate(batch):
        out.setdefault(f.shard, []).append(PageKey(f.key, f.hidden, f.hidden_passage, i < wanted))
    return out


def _key_of(row: Mapping[str, Any]) -> ChunkKey:
    return (
        int(row["ns_id"]),
        bytes.fromhex(str(row["doc_key_hex"])),
        int(row["content_version"]),
        int(row["chunk"]),
    )


async def _admitted(
    passed: dict[ChunkKey, _Checked],
    by_ns: Mapping[int, Entry],
    mirrors: Mapping[str, ReadPlan],
    lost: _Lost,
    deadline: float,
) -> dict[ChunkKey, _Checked]:
    """`passed` less its mirrored copies that main's check does not admit now
    (`access_scope.mirror_admitted`, with each copy's stored list from its shard, read by
    the deadline), and those of a mirror namespace whose mirror leg sent no plan. The
    copies of a shard whose lists were not read are not admitted (`lost`)."""
    out = {k: c for k, c in passed.items() if not is_mirror_name(by_ns[k[0]].namespace)}
    copies: dict[tuple[int, int], dict[ChunkKey, _Checked]] = {}
    for k, c in passed.items():
        if k not in out and by_ns[k[0]].namespace in mirrors:
            copies.setdefault((c.shard, k[0]), {})[k] = c

    async def admitted(shard: int, ns_id: int, held: dict[ChunkKey, _Checked]) -> set[ChunkKey]:
        entry = by_ns[ns_id]
        client = await content_directory.search_client(shard)
        groups = [bytes(c.head["access_group"]) for c in held.values()]
        with ch.namespaces_tag([ns_id]):
            lists = await access_scope.group_lists(client, entry.org_id, ns_id, groups)
        names = {k: str(i).encode() for i, k in enumerate(held)}
        found = {
            names[k]: MirroredCopy(bytes(c.head["access_group"]), str(c.head["access_checked_at"]))
            for k, c in held.items()
        }
        passing = await access_scope.mirror_admitted(
            mirrors[entry.namespace], entry.namespace, found, lists, shown=True
        )
        return {k for k in held if names[k] in passing}

    sends = {key: admitted(*key, held) for key, held in sorted(copies.items())}
    for keys in (await lost.wait(sends, deadline)).values():
        out |= {k: passed[k] for k in keys}
    return out


async def _check(
    org_id: int,
    batch: Sequence[Fused],
    wanted: int,
    scope: AccessScope,
    check: HeadCheck,
    shown: frozenset[UUID],
    lost: _Lost,
    deadline: float,
) -> dict[ChunkKey, _Checked]:
    """One head-check round over `batch`: a statement to each shard holding one of its
    candidates, all at once, by the deadline, which also reads the segments of the passing
    ones among the first `wanted`. A shard whose statement failed or was cut passes none
    (`lost`)."""

    async def one(shard: int, keys: list[PageKey]) -> dict[ChunkKey, _Checked]:
        sql, params = store.page_sql(org_id, keys, scope, check, shown=shown)
        rows = await hedged(
            shard,
            PAGE,
            lambda client, qid: store.page(client, sql, params, qid),
            {k.key[0] for k in keys},
        )
        return {_key_of(r): _Checked(shard, r, list(r["segments"] or ())) for r in rows}

    by_shard = sorted(_page_keys(batch, wanted).items())
    found = await lost.wait({s: one(s, keys) for s, keys in by_shard}, deadline)
    return {k: c for part in found.values() for k, c in part.items()}


async def _read_segments(
    org_id: int,
    page: Sequence[Fused],
    checked: dict[ChunkKey, _Checked],
    lost: _Lost,
    deadline: float,
) -> None:
    """Read the segments of the page's candidates the head check read none for, the margin's
    that replaced refused ones: one statement to each shard holding one, by the deadline.
    A candidate whose segments stay unread is not served (`_hits`)."""
    missing = [f for f in page if not checked[f.key].segments]
    if not missing:
        return

    async def one(shard: int, keys: list[PageKey]) -> None:
        sql, params = store.segments_sql(org_id, keys)
        rows = await hedged(
            shard,
            SEGMENTS,
            lambda client, qid: store.page(client, sql, params, qid),
            {k.key[0] for k in keys},
        )
        for r in rows:
            checked[_key_of(r)].segments = list(r["segments"] or ())

    by_shard = sorted(_page_keys(missing, len(missing)).items())
    await lost.wait({s: one(s, keys) for s, keys in by_shard}, deadline)


@dataclass(frozen=True)
class _Page:
    """The page in fused order, what the head check passed, whether the page is short after
    its last refill round (`short`), how many of the fused list were checked, and the refill
    rounds run."""

    page: list[Fused]
    checked: dict[ChunkKey, _Checked]
    short: bool = False
    walked: int = 0
    rounds: int = 0


async def _page(
    org_id: int,
    fused: Sequence[Fused],
    size: int,
    scope: AccessScope,
    check: HeadCheck,
    shown: frozenset[UUID],
    by_ns: Mapping[int, Entry],
    mirrors: Mapping[str, ReadPlan],
    lost: _Lost,
    deadline: float,
    *,
    room: int | None = None,
    earlier: _Page | None = None,
) -> _Page:
    """The page: the fused top `size` and `content_page_margin` more checked in one round,
    the margin replacing in order what the check refused; while the page is short and the
    fused list holds more, up to `content_refill_rounds` refill rounds of
    `content_refill_heads` each, none past the deadline; then the replacements' segments in
    one more statement a shard. At most `room` of the page are glossary-only. Every
    statement answers by the deadline or loses its part (`lost`). From an `earlier` page,
    the walk goes on from what it checked and passed, with the refill rounds it left."""
    if earlier is None:
        batch = fused[: size + settings.content_page_margin]
        checked = await _check(org_id, batch, size, scope, check, shown, lost, deadline)
        passed = await _admitted(checked, by_ns, mirrors, lost, deadline)
        walked, rounds = len(batch), 0
    else:
        passed, walked, rounds = earlier.checked, earlier.walked, earlier.rounds
    walk = domain.walk(fused, passed, checked=walked, size=size, room=room)
    while walk.short and rounds < settings.content_refill_rounds:
        if time.monotonic() >= deadline:
            lost.cut = True
            break
        batch = fused[walk.checked : walk.checked + settings.content_refill_heads]
        wanted = size - len(walk.page)
        found = await _check(org_id, batch, wanted, scope, check, shown, lost, deadline)
        passed |= await _admitted(found, by_ns, mirrors, lost, deadline)
        walk = domain.walk(fused, passed, checked=walk.checked + len(batch), size=size, room=room)
        rounds += 1
    await _read_segments(org_id, walk.page, passed, lost, deadline)
    return _Page(walk.page, passed, short=walk.short, walked=walk.checked, rounds=rounds)


async def _held_keys(
    page: Sequence[Fused],
    checked: Mapping[ChunkKey, _Checked],
    by_ns: Mapping[int, Entry],
    keys: Mapping[Any, Any],
    lost: _Lost,
    deadline: float,
) -> dict[tuple[int, bytes, int], content_seal.DocumentKey]:
    """The document keys `held_keys` rows keep, by (ns_id, doc_key, content_version), for
    each candidate of `page` whose head in `checked` holds a key whose source key was not
    read: a version a document hold keeps once its source key is gone.
    `shard_holds.held_document_keys` runs once a (namespace, shard) with such a version, by
    the deadline: a run cut or failed opens none of its versions, and says so in `lost`."""
    missing: dict[tuple[int, int], set[tuple[bytes, int]]] = {}
    for f in page:
        head = checked[f.key].head
        ns_id, doc_key, version = f.key[:3]
        entry = by_ns[ns_id]
        if head["wrapped_key"] and (
            (entry.namespace, head["source_id"], int(head["key_no"])) not in keys
        ):
            missing.setdefault((ns_id, entry.shard_of(doc_key)), set()).add((doc_key, version))

    async def held_on(
        ns_id: int, shard_id: int, versions: set[tuple[bytes, int]]
    ) -> dict[tuple[bytes, int], content_seal.DocumentKey]:
        c = await content_directory.search_client(shard_id)
        return await shard_holds.held_document_keys(by_ns[ns_id], c, versions)

    sends = {group: held_on(*group, versions) for group, versions in missing.items()}
    found: dict[tuple[int, bytes, int], content_seal.DocumentKey] = {}
    for (ns_id, _), opened in (await lost.wait(sends, deadline)).items():
        found |= {(ns_id, *v): k for v, k in opened.items()}
    return found


async def _hits(
    org: str,
    page: Sequence[Fused],
    checked: Mapping[ChunkKey, _Checked],
    by_ns: Mapping[int, Entry],
    lost: _Lost,
    deadline: float,
    names: Sequence[str] = (),
) -> tuple[dict[ChunkKey, ContentHit], set[ChunkKey]]:
    """The passages of `page`, whose heads and segments `checked` holds, by key, in page
    order: one Postgres statement reads the source keys their heads name, and each document
    key is unwrapped and its segments opened. A candidate whose head holds no key, or whose
    source key was deleted and no legal hold keeps its document key (`_held_keys`), both
    erased, is left out. A key read the deadline cuts serves no passage, and says so in
    `lost`. A glossary-only candidate is served with the first of the glossary leg's `names`
    its text holds whole, and left out when it holds none: those come back apart, for the
    page to refill."""
    refs = set()
    for f in page:
        head = checked[f.key].head
        if head["wrapped_key"]:
            refs.add((by_ns[f.key[0]].namespace, head["source_id"], int(head["key_no"])))
    if not refs:
        return {}, set()
    if time.monotonic() >= deadline:
        lost.cut = True
        return {}, set()
    try:
        async with asyncio.timeout(deadline - time.monotonic()):
            async with pg.connection() as conn:
                keys = await source_keys.read_keys(conn, org, refs)
    except TimeoutError:
        lost.cut = True
        return {}, set()
    held = await _held_keys(page, checked, by_ns, keys, lost, deadline)
    prepared = [(n, Name.of(n)) for n in names]
    out: dict[ChunkKey, ContentHit] = {}
    unnamed: set[ChunkKey] = set()
    for f in page:
        c = checked[f.key]
        entry = by_ns[f.key[0]]
        source = keys.get((entry.namespace, c.head["source_id"], int(c.head["key_no"])))
        if not c.head["wrapped_key"] or not c.segments:
            continue
        if source is None:
            document_key = held.get(f.key[:3])
            if document_key is None:
                continue
        else:
            wrap_key, _ = content_seal.subkeys(source)
            wrapped = bytes.fromhex(str(c.head["wrapped_key"]))
            document_key = content_seal.unwrap(wrap_key, wrapped)
        rows = [
            {
                "chunk": s[0],
                "window_start": s[1],
                "window_end": s[2],
                "chunk_count": s[3],
                "enc": base64.b64decode(s[4]),
                "hidden": s[5],
                "hidden_reason": s[6],
                "hidden_passage": s[7],
            }
            for s in c.segments
        ]
        _, doc_key, version, chunk = f.key
        opened = segments.opened(rows, document_key, entry.org_id, entry.ns_id, doc_key, version)
        text = segments.window_text(opened, 0)
        name = glossary_search.held_name(text, prepared) if f.glossary else None
        if f.glossary and name is None:
            unnamed.add(f.key)
            continue
        out[f.key] = ContentHit(
            namespace=entry.namespace,
            source_uri=str(c.head["source_uri"]),
            title=str(c.head["title"]),
            tags=tuple(c.head["tags"] or ()),
            content_version=version,
            chunk=chunk,
            text=text,
            score=f.score,
            vector_rank=f.vector_rank,
            lexical_rank=f.lexical_rank,
            glossary_name=name,
            source_class=str(c.head["source_class"]),
            revision=int(c.head["revision"]),
            noise=opened[0].noise,
            keys_rank=f.keys_rank,
            keys_matched=f.keys_matched,
        )
    return out, unnamed


# -- the search ---------------------------------------------------------------------------


def _coverage(
    found: _Round,
    lost: _Lost,
    *,
    early: bool,
    unembedded: Collection[str],
    waiting: Collection[str],
    rescoring_cut: bool,
    page: _Page,
    glossary_cut: bool = False,
    cut: Collection[str] = (),
) -> list[LegCoverage]:
    """The answer's coverage: the namespaces left out; the namespaces whose chunks wait for
    a vector, or are outside their org's embedding cap (`waiting`), searched by their words
    alone, if at all; then one knowledge entry for the first that holds of: the deadline cut
    an embed, the term statistics, a shard's plan or statement, a stage, or the glossary
    leg's match; the term statistics, a shard's plan or statement failed, or a namespace's
    vector leg was lost (named); an early page left a shard unanswered; the page is short
    after its last refill round; the lexical leg's read of a term stopped at a namespace's
    boundary (`cut`, named), which also marks the entry's `lexical` as capped."""
    out = []
    left = content_directory.left_out_coverage(sorted(found.left_out))
    if left is not None:
        out.append(left)
    if waiting:
        out.append(
            LegCoverage(
                leg="knowledge", state="partial", reason=UNEMBEDDED, namespaces=sorted(waiting)
            )
        )
    named: list[str] | None = None
    timed_out = found.cut or found.stats_late or rescoring_cut or lost.cut or glossary_cut
    if (found.late and not early) or timed_out:
        reason = "deadline"
    elif found.failed or found.stats_error is not None or lost.failed or unembedded:
        reason = "input_unavailable"
        named = sorted(unembedded) or None
    elif found.late:
        reason = "not_ready"
    elif page.short:
        reason = PAGE_SHORT
    elif cut:
        reason = "lexical_capped"
        named = sorted(cut)
    else:
        return out
    lexical = "capped" if cut else None
    out.append(
        LegCoverage(
            leg="knowledge", state="partial", reason=reason, namespaces=named, lexical=lexical
        )
    )
    return out


async def _page_stage(
    org: str,
    fused: Sequence[Fused],
    limit: int,
    scope: _Scope,
    check: HeadCheck,
    shown: frozenset[UUID],
    mirrors: Mapping[str, ReadPlan],
    lost: _Lost,
) -> tuple[_Page, list[ContentHit]]:
    """The page stage, by the deadline: the page of `limit` (`_page`) and its passages
    (`_hits`), timed as one stage, with what it lost added to `lost`. With the glossary
    leg's names, at most a quarter of the page is glossary-only, and one whose text holds no
    whole name leaves it: the page walks on once from where it stopped, within the refill
    rounds left, and opens only what it adds."""
    started = time.monotonic()
    paging = _Lost()
    by_ns = {e.ns_id: e for e in scope.entries}
    org_id = scope.entries[0].org_id
    leg = scope.synonyms
    room = glossary_search.glossary_room(limit) if leg is not None else None
    names = [label for label, _ in leg.sought] if leg is not None else []

    async def fetch_page(earlier: _Page | None = None) -> _Page:
        return await _page(
            org_id,
            fused,
            limit,
            scope.access,
            check,
            shown,
            by_ns,
            mirrors,
            paging,
            scope.deadline,
            room=room,
            earlier=earlier,
        )

    page = await fetch_page()
    hits, unnamed = await _hits(org, page.page, page.checked, by_ns, paging, scope.deadline, names)
    if unnamed:
        first = {f.key for f in page.page}
        for key in unnamed:
            del page.checked[key]
        page = await fetch_page(page)
        added = [f for f in page.page if f.key not in first]
        more, unnamed = await _hits(org, added, page.checked, by_ns, paging, scope.deadline, names)
        hits |= more
        if unnamed:
            kept = [f for f in page.page if f.key not in unnamed]
            page = dataclasses.replace(page, page=kept, short=page.walked < len(fused))
    _timed(scope.shape, Stage.PAGE, started, sent=paging.sent)
    lost.add(paging)
    return page, [hits[f.key] for f in page.page if f.key in hits]


def _ranked(r: Rescored) -> domain.Ranked:
    return domain.Ranked(r.candidate.shard, r.candidate.key, r.score, r.hidden, r.hidden_passage)


def _offer_recall(
    org: str,
    scope: _Scope,
    found: _Round,
    lost: _Lost,
    rescoring: vector_leg.Rescoring,
    vectors: Mapping[str, LegQuery],
    shown: frozenset[UUID],
) -> None:
    """Offer the recall check the vector leg's rescoring: only one nothing cut short or
    lost a part of is a sample of the leg's recall, and only of the shards that read their
    slices' own lists."""
    if rescoring.cut or found.late or found.failed or found.cut or lost.failed or lost.cut:
        return
    slices = {
        shard: s.planned.slices
        for shard, s in scope.shards.items()
        if shard in found.answers and s.planned.org_lists is None
    }
    names = {e.ns_id: e.namespace for e in scope.entries}
    org_id = scope.entries[0].org_id
    recall_check.offer(
        org, org_id, slices, names, vectors, scope.access, rescoring.rescored, shown=shown
    )


async def search(
    org: str,
    namespaces: Sequence[str],
    query: str,
    principals: frozenset[bytes],
    *,
    limit: int,
    lexical_weight: float,
    whole_org: bool = False,
    early: bool = False,
    include_hidden: bool = False,
    shared_only: bool = False,
    strict: bool = False,
    audience: Collection[str] = (),
    labels: LabelScope | None = None,
    mirrors: Mapping[str, ReadPlan] | None = None,
    glossary: bool | None = None,
    glossary_namespaces: Sequence[str] = (),
    vector_only: bool = False,
    keys: Sequence[str] = (),
) -> ContentAnswer:
    """Search `namespaces` of `org`, the token's org, each one the caller reads (all the
    org's with `whole_org`), for `query`, as a caller of `principals`, for a page of `limit`
    passages. `early`: answer once every shard passed its p95 rather than at the deadline,
    marked partial when a shard was still waited on. `include_hidden` is refused before any
    read unless a person asks over HTTP. `strict`: refuse a caller whose withhold state was
    not read (`StampsUnread`). `labels`: main's label scope of the read. `mirrors`: the
    mirror leg's plan of each mirror namespace read; a mirrored copy of one without a plan
    is not served. `lexical_weight` scales the lexical leg's fusion weight as main's does;
    it has no default, so each caller passes the weight it serves. `glossary`: run the
    glossary leg (None: as `content_search_glossary` says) over the definitions of
    `glossary_namespaces`, or of the first of `namespaces`, each checked as a read before
    anything is read (`content_glossary`). `vector_only`: no term is read and no glossary or
    exact-key leg runs, so the vector leg alone ranks, as a semantic read does. `keys`: the
    query's candidate keys (`exact_keys.leg_keys`), which the exact-key leg ranks by
    (`_keys_leg`), as main's hybrid search does; none runs no statement of the leg."""
    if include_hidden:
        document_rules.require_person("include_hidden")
    started = time.monotonic()
    async with (
        content_glossary.matching(
            org,
            namespaces,
            query,
            glossary=False if vector_only else glossary,
            glossary_namespaces=glossary_namespaces,
        ) as match,
        _speaker_read(org, () if vector_only else keys) as speaker,
    ):
        plans = mirrors or {}
        shown = frozenset(
            source
            for name, plan in plans.items()
            for source in access_scope.shown_sources(plan, name)
        )
        terms = [] if vector_only else content_bm25.query_terms(query)
        vectors: dict[str, LegQuery] = {}
        room = glossary_search.glossary_room(limit)
        for attempt in range(2):
            scope, found = await _candidates(
                org,
                namespaces,
                principals,
                query,
                terms,
                vectors,
                audience=audience,
                strict=strict,
                shown=shown,
                whole_org=whole_org,
                early=early,
                started=started,
                last=attempt == 1,
                match=match,
                room=room,
            )
            if not found.moved:
                break
            content_directory.forget(org)
        else:
            raise BackendUnavailableError(
                "a namespace moved during the search; retry",
                reason="namespace_moved",
                retry_after_s=1,
            )
        # What rescoring and its follow-ups lose. Completion and the exact-key leg note their
        # losses apart, so they do not void the vector leg's recall sample, and the page its
        # own, for its stage's time; each is added here.
        lost = _Lost()
        if not scope.entries:
            empty = _Page([], {})
            coverage = _coverage(
                found,
                lost,
                early=early,
                unembedded=(),
                waiting=(),
                rescoring_cut=False,
                page=empty,
            )
            return ContentAnswer([], coverage, 0, 0, match.result() if match is not None else None)
        org_id = scope.entries[0].org_id
        keep = vector_leg.keep(len(scope.shards))
        # A namespace with no serving model has no vectors yet: only its words can find it.
        unembedded = [e.namespace for e in scope.entries if e.models and e.models[0] not in vectors]
        # Rescoring, its follow-ups and completion end by their cut-off, leaving the page
        # its p99.
        stage_started = time.monotonic()
        until = _cut_off(scope.shape, scope.deadline, (Stage.PAGE,))

        async def more(c: ShardCandidates) -> ShardCandidates:
            s = scope.shards[c.shard]
            sent = _follow_up(s, org_id, scope, vectors, c.last, keep=keep, shown=shown)
            answer = (await lost.wait({c.shard: sent}, until)).get(c.shard)
            if answer is None:
                return ShardCandidates(c.shard, [], None)
            served = _served(s, answer, found, last=True, follow_up=True)
            return vector_leg.shard_candidates(c.shard, answer.vector, keep, served)

        async def rescore(shard: int, part: Sequence[Candidate]) -> list[Rescored]:
            sent = hedged(
                shard,
                RESCORE,
                lambda client, qid: vector_codes.rescore(
                    client, org_id, part, vectors, query_id=qid
                ),
                {c.ns_id for c in part},
            )
            return (await lost.wait({shard: sent}, until)).get(shard, [])

        vector = [
            vector_leg.shard_candidates(shard, a.vector, keep, found.served[shard])
            for shard, a in sorted(found.answers.items())
        ]
        # Each shard sends its best `room` passages the glossary leg's names alone found,
        # and the page serves at most `room`: the rest would only take completion's places
        # and push ordinary passages down in fusion. The margin covers those the page drops.
        lexical = domain.named_at_most(
            domain.by_read_score(
                (shard, h)
                for shard, a in found.answers.items()
                for h in a.lexical
                if h.ns_id in found.served[shard]
            ),
            room + settings.content_page_margin,
        )
        count = completion_count(scope.entries)
        completing, keying = _Lost(), _Lost()
        depth = fusion_depth(limit)
        check = HeadCheck(labels, include_hidden, shared_only)
        rescoring, completed, key_page = await asyncio.gather(
            vector_leg.rescore_rounds(vector, send=rescore, more=more, until=until, least=depth),
            _complete(org_id, lexical[:count], scope.plan, completing, until, scope.synonyms),
            _keys_leg(scope, found, keys, speaker, vectors, check, shown, limit, keying, until),
        )
        sent = lost.sent or completing.sent or keying.sent
        _timed(scope.shape, Stage.RESCORING, stage_started, sent=sent)
        _offer_recall(org, scope, found, lost, rescoring, vectors, shown)
        lost.add(completing)
        lost.add(keying)
        fusion = read_fusion(lexical_weight)
        fused = domain.fuse(
            [_ranked(r) for r in rescoring.rescored],
            [
                domain.Ranked(c.shard, c.key, c.score, c.hidden, c.hidden_passage, c.named)
                for c in completed
            ],
            depth=depth,
            k=fusion.k,
            weights=fusion.weights,
            keys=key_page,
        )
        page, hits = await _page_stage(org, fused, limit, scope, check, shown, plans, lost)
        coverage = _coverage(
            found,
            lost,
            early=early,
            unembedded=unembedded,
            waiting=[e.namespace for e in scope.entries if e.ns_id in found.unembedded],
            rescoring_cut=rescoring.cut,
            page=page,
            glossary_cut=match is not None and match.cut,
            cut=[e.namespace for e in scope.entries if e.ns_id in scope.plan.cut],
        )
        block = match.result() if match is not None else None
        return ContentAnswer(hits, coverage, len(scope.shards), len(found.answers), block)


__all__ = [
    "CANDIDATES",
    "COMPLETION",
    "FOLLOW_UP",
    "KEYS",
    "KEY_GROUP",
    "ONE",
    "ORG",
    "PAGE",
    "PAGE_SHORT",
    "RESCORE",
    "SEGMENTS",
    "SOME",
    "UNEMBEDDED",
    "ContentAnswer",
    "ContentHit",
    "Stage",
    "answer_times",
    "budget_s",
    "completion_count",
    "fusion_depth",
    "hedged",
    "reset",
    "scope_class",
    "search",
    "stage_times",
]
