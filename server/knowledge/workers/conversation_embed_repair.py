"""Conversation embedding repair: embed the recent turns left without a vector.

conversation.append answers once its message row is in and builds the turn's vector after
the answer (`server.knowledge.app.conversations`). A turn whose vector does not land,
whatever the cause, is left with no vector, or with a failed embed's row that holds none.
Each pass walks the user and assistant turns stored since its cursor, in stored order, up to
`conversations.STORE_GRACE_S` ago, that still owe a vector (`turns_to_embed`), and embeds
each through the replayed-import path (`conversations.finish_turn_embedding`), which leaves
a turn deleted, expired, never embedded or embedded meanwhile as it is, at no try of the
pass. A turn whose embed fails on the walk for its text (too long for the model, or refused
or not answered while the provider embeds a probe) is not read again. It reads only
namespaces that record conversations, and their derived shadows, which hold the turns drawn
from per-item reads. A suspended or deleting org's turns, and those of an org whose model
calls are switched off, are passed over. Each embed is for the turn's org, namespace,
writer and user.

The cursor, on the pass's loom.worker_status row, is the last turn walked, or the last
before the first turn the walk left for a later pass, which the next pass reads again: a
turn of a thread whose lock stays busy, of a namespace or thread an unfinished erasure may
reach (`ErasureUnfinished`), of an identity whose calls are held, or of an org whose key a
metering gateway refuses; until such a hold ends, the passes leave the identity's or the
org's turns without a try (`server.workers.holds`). A pass that walks
every page it may read steps past the turns it left, and one that reaches the window's end
with none left leaves the cursor there. With no cursor, or one older than
`conversation_embed_repair_window_seconds`, the walk starts at the window's edge. Any other
embed failure, which no text explains and every turn may meet as well
(`conversations._held_by`), stops the walk on its turn (`_embed_once`). A store failure a
retry may pass fails the pass, which the supervisor retries from the cursor; any other is
counted and the walk goes on. How far the first turn a walk left trails the window's end is
the pass's `behind_seconds` and the gauge `loom.conversation.embed_repair_lag_seconds`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from server.clients._http_errors import CredentialsRefused
from server.core import naming, org_registry
from server.core.ch_errors import retry_may_pass
from server.core.datetimes import naive_utc_now
from server.core.errors import ErasureUnfinished
from server.embedding.embedder import provider_for
from server.knowledge.app import conversations
from server.knowledge.store import conversations as conversation_repo
from server.knowledge.store.conversations import ThreadLockBusy, WalkedTurn
from server.llm import customer, endpoint_posture, identity
from server.memory.domain.trust import subject_of
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context
from server.workers.holds import Held, hold_seconds
from server.workers.registry import default_max_pass_seconds
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# not a setting: the turns one walk statement reads
_PAGE = 1_000
# not a setting: the pages one pass walks
_PAGES_PER_PASS = 20
# not a setting: the turns one pass tries; a walk with more to try goes on at the next pass
_TRIES_PER_PASS = 100
# not a setting: the reads before a try's embed and the store's statements after it, with
# room for a slow ClickHouse
_STATEMENTS_S = 30.0

# The identities whose calls are held (`_held_as`) and, behind a metering gateway, the orgs
# whose key it refused, each until its hold ends: the passes until then leave their turns
# without a try.
_HELD_WHO: Held[customer.Attribution] = Held()
_REFUSED_KEYS: Held[str] = Held()


@dataclass
class _RepoBackfillState:
    clean_at: datetime | None = None
    full_at: datetime | None = None
    refused: frozenset[str] = field(default_factory=frozenset)


# Per-replica state for rolling-upgrade `repo` catch-up: narrows steady-state scans to a
# short overlap after a clean full pass, while still revisiting the full window
# periodically (for backdated turns and delayed embeds) and immediately whenever a
# previously refused org resumes work.
_REPO_BACKFILL_STATE = _RepoBackfillState()


def _repo_backfill_full_sweep_seconds() -> int:
    """How often repo catch-up revisits the full repair window after a clean pass:
    derived from the live repair window (at least `2 * STORE_GRACE_S`, at most 1 hour)."""
    window_s = settings.conversation_embed_repair_window_seconds
    return max(2 * conversations.STORE_GRACE_S, min(3_600, window_s // 24))


async def _run_repo_backfill(
    now: datetime,
    since: datetime,
    refused: Collection[str],
    counts: dict[str, int],
) -> None:
    """Catch up `repo` on recent embedding rows written by an older build during a
    rolling upgrade. Isolated so a slow or failing catch-up cannot stall embed repair."""
    state = _REPO_BACKFILL_STATE
    current_refused = frozenset(refused)
    every_s = _repo_backfill_full_sweep_seconds()
    clock_back = (state.clean_at is not None and now < state.clean_at) or (
        state.full_at is not None and now < state.full_at
    )
    need_full = (
        state.clean_at is None
        or state.full_at is None
        or clock_back
        or not state.refused.issubset(current_refused)
        or (now - state.full_at) >= timedelta(seconds=every_s)
    )
    backfill_since = (
        since
        if need_full or state.clean_at is None
        else max(since, state.clean_at - timedelta(seconds=2 * conversations.STORE_GRACE_S))
    )
    status: dict[str, bool] = {}
    try:
        written = await conversation_repo.backfill_embedding_repos(
            since=backfill_since,
            exclude_orgs=refused,
            max_execution_time=max(1, int(min(30.0, pass_context.time_left() - 10.0))),
            status=status,
        )
        counts["repos_backfilled"] = written
    except Exception as e:  # noqa: BLE001 — repo catch-up must not stall embed repair
        pass_context.note_failure(e, "conversation embedding repo backfill")
        if not need_full:
            state.refused |= current_refused
        return
    if written > 0:
        # An older build wrote unstamped rows: revisit the full window on the next pass.
        state.clean_at = None
        state.full_at = None
        state.refused = frozenset()
    elif status.get("complete") or status.get("admitted_complete"):
        state.clean_at = now
        if need_full:
            state.full_at = now
            state.refused = current_refused
        else:
            state.refused |= current_refused
    elif not need_full:
        state.refused |= current_refused


def _try_s() -> float:
    """The longest one try takes under the live settings: its statements, the thread lock's
    wait, and the embed and the probe after it, each with its retries and the request in
    flight. A pass with less time left stops at the turn."""
    bedrock = provider_for(settings.embedding_model) == "bedrock"
    request_s = settings.llm_request_timeout_s if bedrock else settings.http_client_timeout_s
    call_s = settings.embedding_retry_total_s + request_s
    return _STATEMENTS_S + conversation_repo.LOCK_WAIT_S + 2 * call_s


def max_pass_seconds() -> float:
    """The pass deadline, read at each pass's admission: the usual deadline of a worker of
    its interval, the time in which the walk starts tries, and the longest try after it, so
    the supervisor never cuts a try the walk started."""
    interval = settings.conversation_embed_repair_interval_seconds
    return default_max_pass_seconds(interval) + _try_s()


def _resumed() -> WalkedTurn | None:
    """The turn the last pass stopped at; None when it left none this build can read."""
    raw = pass_context.resume_cursor()
    if not raw:
        return None
    try:
        ts, org, namespace, thread_id, agent, msg_id = json.loads(raw)
        stopped = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return WalkedTurn(stopped, org, namespace, thread_id, agent, msg_id)


def _set_cursor(turn: WalkedTurn) -> None:
    ts, org, namespace, thread_id, agent, msg_id = turn[:6]
    pass_context.set_cursor(json.dumps([ts.isoformat(), org, namespace, thread_id, agent, msg_id]))


def _attribution(turn: WalkedTurn) -> customer.Attribution:
    """Whom `turn`'s embed is for: its org and its thread's namespace (a turn its derived
    shadow holds is that namespace's, as its append was), its writer and its user."""
    namespace = naming.target_of(turn.namespace)
    return customer.Attribution(turn.org, namespace, subject_of(turn.writer), turn.user_id)


async def _repair(turn: WalkedTurn) -> conversations.TurnEmbedding:
    """Embed `turn` for whom it is for: `embedded`, `failed` when its embed brought no
    vector, or `left` for a turn that gets none (deleted, expired, never embedded or
    embedded meanwhile). In a derived shadow only the copy walked is read and embedded, not
    another reader's copy under the same msg_id."""
    sets = (turn.label_set_id,) if naming.is_shadow(turn.namespace) else None
    key = conversations.TurnKey(
        turn.org, turn.namespace, turn.agent, turn.thread_id, turn.msg_id, sets
    )
    with customer.attributed(_attribution(turn)):
        return await conversations.finish_turn_embedding(key)


@dataclass
class _Pass:
    """What one pass counts and passes over: the orgs that refuse work (`refused`), the orgs
    whose model calls are off (`held_orgs`), the threads whose lock stayed held once (a busy
    lock is waited for once per thread in a pass, the thread named as its lock names it,
    `_thread`), the namespaces, or the threads, that an unfinished erasure may reach
    (`erasing`: each is asked once in a pass), and the first turn it left for a later pass
    (`deferred`); whether a call's identity keeps its namespace (`apart`, read once a pass,
    so a hold's key has one shape in it)."""

    refused: Collection[str] = ()
    held_orgs: set[str] = field(default_factory=set)
    apart: bool = False
    counts: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(
            (
                "walked",
                "tried",
                "embedded",
                "failed",
                "busy",
                "held",
                "repos_backfilled",
                "behind_seconds",
            ),
            0,
        )
    )
    busy_threads: set[tuple[str, str, str]] = field(default_factory=set)
    erasing: set[tuple[str, ...]] = field(default_factory=set)
    # The first turn left for a later pass: the cursor stays before it, so the next pass
    # reads it again with every turn after it that still owes a vector.
    deferred: WalkedTurn | None = None

    def defer(self, turn: WalkedTurn) -> None:
        if self.deferred is None:
            self.deferred = turn


def _held_as(run: _Pass, turn: WalkedTurn) -> customer.Attribution:
    """The key a hold of `turn`'s calls is kept under: its identity as the gateway's
    identity headers name it (`identity.split_by`)."""
    return identity.split_by(_attribution(turn), apart=run.apart)


def _takes(run: _Pass, turn: WalkedTurn) -> bool:
    """Whether the pass takes `turn` at all: its org takes work and its model calls are on.
    A turn it does not take is passed over."""
    return turn.org not in run.held_orgs and org_registry.takes_work(turn.org, run.refused)


def _thread(turn: WalkedTurn) -> tuple[str, str, str]:
    """The thread of `turn` as its lock names it (`saved_message_write_lock`): its
    namespace's, for a turn its derived shadow holds too."""
    return turn.org, naming.target_of(turn.namespace), turn.thread_id


def _erasing(run: _Pass, turn: WalkedTurn) -> bool:
    """Whether an erasure this pass met may reach `turn`: one of its namespace, as its lock
    names it (`_thread`), or of its thread."""
    thread = _thread(turn)
    return thread[:2] in run.erasing or thread in run.erasing


async def _walk(page: list[WalkedTurn], run: _Pass) -> int:
    """Embed the turns of `page`, in order, while the pass's tries and time last, the cell
    gate stays open, the pass is not stopped and `_embed_once` does not stop the walk; how
    many turns of the page it walked. A turn the pass does not take (`_takes`) is passed
    over; a turn of a busy thread, of a namespace or thread an unfinished erasure may reach,
    or of a held identity or org key, is left for a later pass, counted `busy` or `held`,
    and the cursor moves no further."""
    counts = run.counts
    for walked, turn in enumerate(page):
        if org_registry.gate_shut():
            return walked  # the cursor holds: no org may be taken now
        if pass_context.stop_requested():
            return walked  # the pass was stopped, or this process's lease went stale
        if counts["tried"] == _TRIES_PER_PASS or pass_context.time_left() < _try_s():
            return walked
        if not _takes(run, turn):
            pass
        elif _thread(turn) in run.busy_threads:
            counts["busy"] += 1
            run.defer(turn)
        elif (
            _erasing(run, turn)
            or _REFUSED_KEYS.left(turn.org)
            or _HELD_WHO.left(_held_as(run, turn))
        ):
            counts["held"] += 1
            run.defer(turn)
        elif not await _embed_once(turn, run):
            return walked  # the cursor holds on this turn until its embed is not held
        counts["walked"] += 1
        if run.deferred is None:
            _set_cursor(turn)
    return len(page)


async def _embed_once(turn: WalkedTurn, run: _Pass) -> bool:
    """Embed `turn` once and count how it went; False when the embed was held for every org,
    which stops the walk on this turn."""
    counts = run.counts
    counts["tried"] += 1
    try:
        outcome = await _repair(turn)
    except ThreadLockBusy:
        run.busy_threads.add(_thread(turn))
        counts["busy"] += 1
        run.defer(turn)
    except ErasureUnfinished as e:
        # The erasure's scope, not the store: the pass leaves the turns it may reach and
        # walks on, so other namespaces' turns are not held behind it.
        thread = _thread(turn)
        run.erasing.add(thread[:2] if e.whole_namespace else thread)
        counts["held"] += 1
        run.defer(turn)
    except customer.ModelCallsDisabled:
        run.held_orgs.add(turn.org)
        counts["held"] += 1
    except CredentialsRefused as e:
        pass_context.note_failure(e, "conversation embedding repair")
        # Behind a metering gateway the key refused is the org's; without one it is the
        # deployment's, which refuses every turn after it alike.
        if not settings.inference_customer_header:
            return False
        _REFUSED_KEYS.hold([turn.org], settings.inference_refusal_cooldown_seconds)
        counts["held"] += 1
        run.defer(turn)
    except customer.GROUP_HOLDS as e:
        _HELD_WHO.hold([_held_as(run, turn)], hold_seconds(e))
        counts["held"] += 1
        run.defer(turn)
    except conversations.EMBED_HOLDS as e:
        pass_context.note_failure(e, "conversation embedding repair")
        return False
    except Exception as e:
        # A store that cannot answer now fails the pass, retried from this turn.
        if retry_may_pass(e):
            raise
        counts["failed"] += 1
        pass_context.note_failure(e, "conversation embedding repair")
    else:
        if outcome == "left":
            counts["tried"] -= 1  # a turn left as it is costs the pass no try
        else:
            counts[outcome] += 1
    return True


async def run_pass() -> dict[str, int]:
    """One walk of up to `_PAGES_PER_PASS` pages and `_TRIES_PER_PASS` tries; the counts it
    leaves on its pass row."""
    with record_pass("conversation_embed_repair") as rec:
        run = _Pass()
        counts = rec.outcome = run.counts
        refused = await org_registry.work_refused()
        if refused is None:  # a shut cell gate: nothing may be taken
            return counts
        run.refused = refused
        run.held_orgs = set(await customer.switched_off_orgs())
        run.apart = endpoint_posture.keeps_namespaces_apart()
        now = naive_utc_now()
        since = now - timedelta(seconds=settings.conversation_embed_repair_window_seconds)
        until = now - timedelta(seconds=conversations.STORE_GRACE_S)
        after = _resumed()
        if after is None or after.ts <= since:
            after = WalkedTurn(since, "", "", "", "", "")
        caught_up = False
        left = after  # the first turn the walk leaves, or the last it walked
        for _ in range(_PAGES_PER_PASS):
            page = await conversation_repo.turns_to_embed(
                after, since=since, until=until, limit=_PAGE
            )
            walked = await _walk(page, run)
            if walked:
                after = left = page[walked - 1]
            if walked < len(page):
                left = page[walked]
                break
            if len(page) < _PAGE:
                caught_up = True
                break
        else:
            # Every page walked short of the window's end: the turns left for a later pass
            # filled them, so the cursor steps past those too.
            run.deferred = None
            _set_cursor(after)
        if run.deferred is not None:
            left = run.deferred  # the next walk starts before it
        elif caught_up:
            # Every turn up to the window's end that needed a vector was walked: the next
            # walk starts there.
            _set_cursor(WalkedTurn(until, "", "", "", "", ""))
        if run.deferred is not None or not caught_up:
            # How far the first turn the walk left trails the window's end.
            counts["behind_seconds"] = max(0, int((until - left.ts).total_seconds()))
        metrics_gauges.set_conversation_embed_lag(counts["behind_seconds"])
        # Catch up `repo` on recent embedding rows written with `embedding_dim > 0` by an
        # older build during a rolling upgrade; `turns_to_embed` skips those rows. Runs
        # after the walk and isolated so a slow or failing catch-up cannot stall repair.
        if (
            not pass_context.stop_requested()
            and not org_registry.gate_shut()
            and pass_context.time_left() > _STATEMENTS_S
        ):
            await _run_repo_backfill(now, since, run.refused, counts)
        return counts
