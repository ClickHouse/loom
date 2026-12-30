"""Blacklist sweep: a pattern reaches the rows written before it.

`blacklist.add` refuses future writes (422 on `memory.set`, dropped entries on the bulk
path) and filters search. A row stored before the pattern existed stays in the table,
and readers that do not go through search still see it. The sweep finds the live rows a
pattern matches — inside the caller's org, and inside the namespace for a
namespace-scoped pattern — and tombstones them through the one by-id funnel that also
mirrors the tombstone onto the embeddings table. `memory_drops` records the rows removed
by namespace, so the ledger says what a Refuse removed, and the namespace's webhooks get
a `memory.tombstoned` event per row. It matches every row of the pattern's scope, the
namespace's derived shadow and, for an org pattern, every namespace of the org included,
and answers, announces and records only those the caller's label scope admits: a match
the caller cannot read is tombstoned unannounced and uncounted, as memory.delete removes
a version it does not serve, its statements as private work that notes no label for the
request's audit rows. Neither the answer, the request's figures, its ledger row's
arguments nor its governance record say whether there were such matches: the sweep holds
its request's store figures back (the match reads their bytes), and writes its record
whatever it matched. Two channels still can. The response time, with the ledger row's
timings, grows with their tombstones, up to `limit` of them, each part of them a
protection read, a head read and an insert, and under Postgres with every head of the
scope the match reads. On ClickHouse the CPU of the match query, which sorts and returns
them, is the request's, and `cost.summary` joins it to the request by its id. A token
narrowed to one user never reaches a sweep (no blacklist op is in NARROW_SAFE_OPS).

On ClickHouse, matching is the SQL twin of `server.memory.app.blacklist_guard.find_match`:
`positionCaseInsensitiveUTF8(value, pattern) > 0` for a substring pattern (in any case, like
the in-process check) and `match(value, pattern)` for a regex, as written. Both regex
matchers run RE2, and the write path compiles with `.` matching a newline as ClickHouse
does, so a sweep tombstones the rows a write of the same value would be refused for. The
match reads with sequential consistency, and each head read for its tombstone is judged
again in process (`_matcher`, the write path's rules): one whose text a writer has changed
since stays when the pattern no longer matches it, and so does one ClickHouse folds into a
match the in-process check does not. The tombstone lands only over the head judged: a
write, a copy or a delete that lands first refuses it, and the sweep reads and judges the
row again. A write that read its key before the tombstone and lands after it starts over
(`store.write_fence.checked_write`), so it is checked against the pattern too.

Under the Postgres authority ClickHouse may trail it, and after a restore of Postgres
alone it holds the tombstones of earlier sweeps over heads the restore made live again.
The sweep matches the authority's live heads instead, and neither reads nor waits for
ClickHouse. A head's value is sealed under its memory's content key, so no SQL
condition can read it: the match reads every live head of the scope, a page at a time in
key order, sealed, and the sweep's thread opens each page and judges each head with
`_matcher`. That is a superset of ClickHouse's match confirmed with the rules that
confirm each of ClickHouse's matches. The two differ only where ClickHouse folds case per
code point and Python's `lower` does not (a final sigma, a titlecase digraph), in a row
whose stored text holds the character itself rather than the `\\u` escape `memory.set` and
`memory.bulk_set` store: ClickHouse leaves such a row out, and the in-process check
matches it, as the write path refuses it.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import itertools
import logging
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from operator import itemgetter
from typing import Any

from server.core import audit_label, governance_journal, label_scope, naming, pg, request_work
from server.core.ch import sequential_reads, uncounted_in_request
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.errors import LoomServerError, ValidationError, caller_text
from server.core.logging_config import log_value
from server.memory.app import webhooks
from server.memory.app.provenance import writer_actor
from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX
from server.memory.domain.protection import is_protected, protected_sql
from server.memory.store import protection_gate
from server.memory.store.lifecycle import CONTENDED_TRIES
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import IdentityKey, MemoryRow, identity_key, stored_value_text
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the rows one insert tombstones. It holds the write fence of each of its
# keys until it ends, and compares each head on the event loop, so a whole sweep in one
# insert would stop the writes of its keys for as long as it runs and meet more moved heads.
PART_ROWS = 500

# not a setting: the heads one read of the authority returns, which the sweep's thread
# opens and judges in one call, and of which it keeps only the matches.
HEAD_PAGE = 1000

# A sweep judges a page of texts, which takes seconds under a costly regex: on a thread of
# its own, one sweep at a time in a process, so it holds neither the event loop nor the
# threads a write's check waits for (`blacklist_guard.MATCHER_THREADS`).
_JUDGE = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-sweep")


@dataclass(frozen=True)
class SweepResult:
    pattern_id: str
    matched: int
    tombstoned: int
    truncated: bool
    error: str = ""
    protected: int = 0  # matched rows left, for only a person may delete them


def sweep_where(pattern_type: str, scope: str, namespace: str) -> tuple[str, dict[str, Any]]:
    """The predicate's variable part and its params (org/pattern added by caller). A
    namespace pattern matches the namespace and its derived shadow."""
    parts = ["org = {org:String}", "tombstoned_at IS NULL", "status != 'tombstoned'"]
    params: dict[str, Any] = {}
    if scope == "namespace":
        parts.append("namespace IN {names:Array(String)}")
        params["names"] = naming.key_names(namespace)
    if pattern_type == "regex":
        parts.append("match(value, {pat:String})")
    else:
        parts.append("positionCaseInsensitiveUTF8(value, {pat:String}) > 0")
    return " AND ".join(parts), params


def _matcher(pattern: str, pattern_type: str) -> Callable[[str], bool]:
    """The sweep's predicate on a value's stored text, by the write path's rules: a
    substring in any case, or the RE2 pattern the write path runs (`.` matching a newline,
    as ClickHouse's `match` has it). Under Postgres it is the match; on ClickHouse it
    judges each match again before its tombstone."""
    if pattern_type == "regex":
        from server.memory.app.blacklist_guard import compile_regex

        compiled = compile_regex(pattern)
        return lambda text: compiled.search(text) is not None
    folded = pattern.lower()
    return lambda text: folded in text.lower()


def sweep_error_text(e: Exception) -> str:
    """A failure as the sweep answers it, "<code>: <message>": a Loom error's own code and
    message, SWEEP_FAILED for any other (the server log has its summary)."""
    if isinstance(e, LoomServerError):
        return f"{e.code}: {e}"[:200]
    return "SWEEP_FAILED: the sweep did not finish; the server log has the cause"


@dataclass
class _Tombstoner:
    """A sweep's tombstones, a namespace at a time (one restored from another's snapshot
    keeps the memory ids) and `PART_ROWS` rows at a time, each part the caller may read
    announced as it lands and the namespace's recorded in one drop row. A tombstone lands
    only over the head it judged, so `landed` holds the rows deleted and no other. A row the
    namespace's protection keeps from the caller stays (`protected`, of the rows the caller
    reads). A row whose head kept moving stays too, and `refused` holds its refusal for the
    sweep to raise once it has judged every other row."""

    org: str
    pattern_id: str
    ch: Any
    skip: Callable[[MemoryRow], bool]
    when: datetime = field(default_factory=naive_utc_now)
    landed: list[tuple[str, str]] = field(default_factory=list)  # (namespace, memory_id)
    protected: set[tuple[str, str]] = field(default_factory=set)
    refused: AdmissionContendedError | None = None

    @property
    def reason(self) -> str:
        return f"{SWEEP_REASON_PREFIX}{self.pattern_id}"[:512]

    async def tombstone(self, ids: set[tuple[str, str]], *, announced: bool = True) -> None:
        """Tombstone `ids`, (namespace, memory_id) pairs; unless `announced`, rows the
        caller may not read: no webhook, drop row, count or failure names them, their
        statements run uncounted in the request (`ch.uncounted_in_request`), and no audit
        row of the request takes their labels (`audit_label.unnoted`), so the call's ledger
        row keeps its arguments as without them. Those a failure leaves stay live for the
        next sweep, as a delete leaves a version it does not serve."""
        if announced:
            await self._tombstone(ids, announced=True)
            return
        with uncounted_in_request(), audit_label.unnoted():
            await self._tombstone(ids, announced=False)

    async def _tombstone(self, ids: set[tuple[str, str]], *, announced: bool) -> None:
        from server.memory.app.drops import record_drop

        for ns, group in itertools.groupby(sorted(ids), key=itemgetter(0)):
            matched = [mid for _, mid in group]
            before = len(self.landed)
            try:
                for part in itertools.batched(matched, PART_ROWS):
                    await self._tombstone_part(ns, list(part), announced=announced)
            except Exception as e:
                if announced:
                    raise
                # an error would say such matches exist
                self._log_unread(error_summary(e))
            finally:
                # In a failure too: the ledger names what the parts before it removed.
                if n := len(self.landed) - before:
                    record_drop(self.org, ns, "blacklist.sweep", f"pattern:{self.pattern_id}", n=n)

    async def _tombstone_part(self, ns: str, ids: list[str], *, announced: bool) -> None:
        """Tombstone the rows of a part. A part with a head that moved since it was read
        lands nothing: it is read and judged again in halves, down to the row that moved,
        which gets `CONTENDED_TRIES` tries. A busy fence is no moved head: it ends the sweep,
        since each try waits up to the write limit."""
        waiting = [(ids, 1)]
        while waiting:
            part, tried = waiting.pop()
            write = functools.partial(self._tombstone_in, ns, part, announced=announced)
            try:
                done = await protection_gate.rejudged(write)
            except AdmissionContendedError as e:
                if len(part) > 1:
                    half = len(part) // 2
                    waiting += [(part[half:], 1), (part[:half], 1)]
                elif tried < CONTENDED_TRIES:
                    waiting.append((part, tried + 1))
                elif announced:
                    self.refused = e
                else:
                    self._log_unread(error_summary(e))
                continue
            if announced:
                # Before the events: a cancel between the two leaves no landed row unnamed.
                self.landed.extend((ns, str(change["memory_id"])) for change in done)
                await webhooks.announce([("memory.tombstoned", change) for change in done])

    def _log_unread(self, why: str) -> None:
        log.warning(
            "blacklist sweep %s: matches the caller does not read stay: %s",
            log_value(self.pattern_id),
            why,
        )

    async def _tombstone_in(
        self, ns: str, ids: list[str], *, announced: bool
    ) -> list[dict[str, Any]]:
        """One pass over the matches of a namespace: the rows it tombstoned. A protected
        row stays, counted once the pass lands (a refused one is judged again), and
        answered only when the caller reads it (`announced`)."""
        import server.memory.store as memory_repo

        leaves = await protection_gate.skipper(self.org, ns, "delete", counted=False, ch=self.ch)
        kept: set[tuple[str, str]] = set()

        def stays(head: MemoryRow) -> bool:
            if self.skip(head):
                return True
            if left := leaves(head):
                kept.add((ns, str(head.memory_id)))
            return left

        # `stays` judges the current text, and after a refused commit the version that
        # commit judged.
        done = await memory_repo.tombstone_cascade_by_ids(
            self.org,
            ids,
            when=self.when,
            update=lambda _e: {"expire_reason": self.reason},
            ch=self.ch,
            namespace=ns,
            skip=stays,
            skip_on=_JUDGE,
        )
        if kept:
            protection_gate.count_skipped("delete", len(kept))
        if announced:
            self.protected |= kept
        return done


async def _clickhouse_matches(
    ch: Any,
    org: str,
    pattern: str,
    pattern_type: str,
    scope: str,
    namespace: str,
    served: label_scope.LabelScope,
    limit: int,
) -> list[dict[str, Any]]:
    """Under the ClickHouse authority: the live rows of the pattern's scope it matches, each
    with whether the caller reads it (`served`), up to `limit + 1` of each, the rows a
    person stands behind last."""
    where, params = sweep_where(pattern_type, scope, namespace)
    params.update({"org": org, "pat": pattern, "lim": int(limit) + 1})
    shown = label_scope.namespaces_sql(served, params, table="loom.memory")
    # A write acts on what it reads: a row published moments ago is matched too.
    with sequential_reads():
        # A page of the matches the caller reads and one of the rest, so a match it cannot
        # read never takes a read one's place or reads as more to sweep.
        rows: list[dict[str, Any]] = await ch.query_all(
            f"""
            SELECT memory_id, namespace, {shown} AS served FROM loom.memory FINAL
            WHERE {where}
            -- the rows a person stands behind come last: the sweep leaves them where
            -- the rule is on
            ORDER BY {protected_sql()}
            LIMIT {{lim:UInt32}} BY served
            """,
            params=params,
        )
    return rows


async def _live_pages(org: str, scoped: str | None) -> AsyncGenerator[list[Any]]:
    """The authority's live heads of a namespace pattern's namespace and its derived
    shadow, or of every namespace of the org, `HEAD_PAGE` a read in key order, sealed
    (`pg_memory.swept_heads`)."""
    from server.memory.store import pg_memory

    for name in [None] if scoped is None else naming.key_names(scoped):
        after: IdentityKey | None = None
        while True:
            page = await pg_memory.swept_heads(org, name, after=after, limit=HEAD_PAGE)
            yield page
            if len(page) < HEAD_PAGE:
                break
            after = identity_key(page[-1])


def _judged(
    page: list[Any], matches: Callable[[str], bool], served: label_scope.LabelScope
) -> list[tuple[bool, bool, str, str]]:
    """The heads of a page the pattern matches, each opened (`pg_memory.open_swept`) and
    judged on the sweep's thread: whether the caller reads it (`served`), whether a person
    stands behind it, and its namespace and id. A head matches live as `sweep_where` reads
    a row: no tombstone stamp (the read's own condition) and not `tombstoned`."""
    from server.memory.store import pg_memory

    out = []
    for record in page:
        head = pg_memory.open_swept(record)
        if head.get("status") == "tombstoned" or not matches(str(head.get("value") or "")):
            continue
        read = label_scope.admits(head, served, table="loom.memory")
        out.append((read, is_protected(head), str(head["namespace"]), str(head["memory_id"])))
    return out


async def _authority_matches(
    org: str,
    scoped: str | None,
    matches: Callable[[str], bool],
    served: label_scope.LabelScope,
    limit: int,
) -> list[dict[str, Any]]:
    """Under the Postgres authority: the live heads of the pattern's scope it matches, as
    `_clickhouse_matches` answers ClickHouse's rows. Each head's value is sealed under its
    memory's content key, so no SQL condition reads it: the read takes every live head of
    the scope, and the sweep's thread opens and judges each page (`_judged`), so the event
    loop only awaits it. The read stops once the caller reads `limit + 1` matches nobody
    stands behind, which no later head can displace. Its statements are private work
    (`ch.uncounted_in_request`), since how many it takes grows with the heads the caller
    cannot read."""
    take = limit + 1
    # (served, protected): the matches of each kind, in key order.
    picked: dict[tuple[bool, bool], list[tuple[str, str]]] = {
        (read, held): [] for read in (True, False) for held in (True, False)
    }
    loop = asyncio.get_running_loop()
    with uncounted_in_request():
        async with contextlib.aclosing(_live_pages(org, scoped)) as pages:
            async for page in pages:
                for read, held, ns, mid in await loop.run_in_executor(
                    _JUDGE, _judged, page, matches, served
                ):
                    if len(picked[read, held]) < take:
                        picked[read, held].append((ns, mid))
                if len(picked[True, False]) == take:
                    break
    return [
        {"namespace": ns, "memory_id": mid, "served": int(read)}
        for read in (True, False)
        for ns, mid in [*picked[read, False], *picked[read, True]][:take]
    ]


async def sweep_pattern(
    *,
    org: str,
    namespace: str,
    pattern_id: str,
    pattern: str,
    pattern_type: str,
    scope: str,
    limit: int | None = None,
    ch: Any = None,
) -> SweepResult:
    """Tombstone the live rows the pattern matches: up to `limit` that it matched and the
    caller reads, `truncated` when there are more, and as many it does not read. Under the
    Postgres authority it matches the authority's live heads, so a head ClickHouse holds
    deleted (after a restore of Postgres alone) or does not hold yet is matched too. A
    failed match is answered in `error`, as is a failure after a row may have landed, with
    what is known to have; one while tombstoning before that raises. A failure over matches
    the caller does not read is answered as if they had not matched: they stay for the next
    sweep."""
    if limit is None:
        limit = settings.memory_blacklist_sweep_limit
    # The match reads the matches the caller cannot read too, and its figures would say
    # whether there are any: the request's `Server-Timing` and ledger row carry no
    # statement figures, whatever it matched.
    request_work.withhold_store_parts()
    from server.core.repo_base import _default_client

    # A regex the write path cannot run is the caller's to fix, and the reason names only
    # the pattern.
    try:
        matches = _matcher(pattern, pattern_type)
    except ValidationError as e:
        return SweepResult(pattern_id, 0, 0, False, error=e.message[:200])
    ch = ch or _default_client()
    scoped = namespace if scope == "namespace" else None
    # Each match is judged by the caller's label scope: one it may not read is removed
    # too, and never answered or announced.
    reader = await label_scope.scope(org, None if scoped is None else [scoped])
    served = label_scope.without_requested(reader)
    try:
        if pg.enabled():
            rows = await _authority_matches(org, scoped, matches, served, limit)
        else:
            rows = await _clickhouse_matches(
                ch, org, pattern, pattern_type, scope, namespace, served, limit
            )
    except Exception as e:  # noqa: BLE001 — a failed sweep must not fail the add
        log.warning(
            "blacklist sweep %s: match query failed: %s",
            log_value(pattern_id),
            error_summary(e),
        )
        # The driver's text can carry the statement and the server's address.
        return SweepResult(
            pattern_id, 0, 0, False, error=f"the match query failed ({caller_text(e)})"
        )

    def no_match(head: Any) -> bool:
        return not matches(stored_value_text(head))

    read = [(str(r["namespace"]), str(r["memory_id"])) for r in rows if r["served"]]
    unread = [(str(r["namespace"]), str(r["memory_id"])) for r in rows if not r["served"]]
    truncated = len(read) > limit
    found, hidden = set(read[:limit]), set(unread[:limit])
    tombstoner = _Tombstoner(org, pattern_id, ch, no_match)

    def result(error: str = "") -> SweepResult:
        # Of the matches the caller reads, those tombstoned and those left protected.
        landed, kept = tombstoner.landed, tombstoner.protected
        return SweepResult(
            pattern_id, len(found), len(landed), truncated, error, protected=len(kept)
        )

    # The record names the pattern, which the journal seals; `loom reconcile` lists it for
    # re-issue, or the republication carries it. A long one is named by its SHA-256; its
    # row keeps the text. A sweep that matches nothing is recorded too: a record only when
    # it matched would say whether it matched rows the caller cannot read.
    removal = governance_journal.removal(
        "blacklist.sweep",
        org=org,
        namespace=namespace,
        body={
            "pattern_id": pattern_id,
            **governance_journal.text_field("pattern", pattern),
            "pattern_type": pattern_type,
            "scope": scope,
        },
        actor=writer_actor(),
        filed_on="namespace" if scope == "namespace" else "org",
    )
    try:
        async with removal:
            await tombstoner.tombstone(found)
            await tombstoner.tombstone(hidden, announced=False)
            if tombstoner.refused is not None:
                raise tombstoner.refused
    except Exception as e:  # once a row may have landed, the answer names what did
        if not found:
            # With no match the caller reads, it answers as a sweep that matched nothing
            # whether or not it matched others: an error would say which.
            log.warning(
                "blacklist sweep %s: no match the caller reads, and any other stays: %s",
                log_value(pattern_id),
                error_summary(e),
            )
            return result()
        # By the rows the caller reads alone: which answer it gets would else say that it
        # has matches it cannot read.
        if not tombstoner.landed and not pg.may_have_committed(e):
            raise
        # A summary only: the rows this path writes match the pattern, often a secret.
        log.warning(
            "blacklist sweep %s: stopped after %d: %s",
            log_value(pattern_id),
            len(tombstoner.landed),
            error_summary(e),
        )
        return result(sweep_error_text(e))
    return result()
