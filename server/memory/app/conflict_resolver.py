"""The conflict resolver: one LLM judgement per marked row against its nearest live
peers, and the action on each pair (`domain.conflict_resolution.action_for`). Its
invariants are in docs/architecture/memory-architecture.md (the conflict resolver)."""

from __future__ import annotations

import asyncio
import calendar
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

import httpx

import server.memory.store as memory_repo
from server.core import shielded
from server.core.errors import ModelCallRefused, PreconditionFailedError, ProviderUnavailableError
from server.core.leases import LeaseUnavailable
from server.core.naming import is_anonymous_user, same_session
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.llm import customer
from server.llm.fake import FakeLLMClient
from server.memory.app import intent_marks
from server.memory.app.projection_errors import ProjectionScope
from server.memory.domain import conflict_resolution as cr
from server.memory.domain import fact_scope, memory_stage
from server.memory.domain.conflicts import conflict_peer, plain_claim
from server.memory.domain.memory_types import judged_alone
from server.memory.domain.sensitivity import reads_high, value_reads_high
from server.memory.domain.trust import subject_of
from server.memory.store import conflict_resolver as queue
from server.memory.store import protection_gate
from server.observability.genai import llm_stage
from server.settings import settings

log = logging.getLogger(__name__)

AUDIT_EVENT = "memory.conflict_resolver"
# The judge's thresholds were measured at this reasoning effort (OpenAI models).
REASONING_EFFORT = "low"
_LIVE = ("active", "conflicted")


class ModelUnavailable(RuntimeError):
    """The provider refused the resolver's model or key (401, 403, 404): the same
    answer for every row, so the pass stops and the rows stay owed."""


class Unanswered(RuntimeError):
    """Two answers with nothing usable (cut at the output cap, or malformed): asking
    again gets the same, so the row is stamped judged and counted errored."""


# The stop reasons of an answer cut at the output cap (OpenAI, Anthropic).
_CUT = ("length", "max_tokens")


class JudgedThenFailed(RuntimeError):
    """A failure after the judge answered (its cause the error): the call was paid, so
    the worker counts it as an attempt."""


class PeerBehind(RuntimeError):
    """A flagged peer's change is held by the Postgres authority but not yet by ClickHouse:
    the row waits, with no call and no attempt, and is judged with all its peers once
    ClickHouse holds it."""


class Unjudgeable(RuntimeError):
    """The provider refused this row's request for a reason of its own (a 4xx other
    than 408, 409 and 429): asking again gets the same answer."""


@dataclass
class Counts:
    """One pass, for the worker status and the log line."""

    judged: int = 0
    retired: int = 0
    flagged: int = 0
    cleared: int = 0
    skipped_no_action: int = 0
    skipped_changed: int = 0
    # Pinned rows, and those only a person may retire: a person settles their conflicts.
    skipped_pinned: int = 0
    skipped_budget: int = 0
    # Rows held back while a flagged peer's change is not yet in ClickHouse.
    skipped_behind: int = 0
    # Namespaces left out of the pass's queue read: over their daily cost cap.
    capped_namespaces: int = 0
    errored: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)

    def add(self, other: Counts) -> None:
        """Add `other`'s counts to these: a row's own, into its pass's."""
        for name, value in asdict(other).items():
            setattr(self, name, getattr(self, name) + value)


def _client() -> Any:
    from server.llm.client import get_llm_client_without_fallback

    return get_llm_client_without_fallback(
        settings.conflict_resolver_model, reasoning_effort=REASONING_EFFORT
    )


def model_missing() -> str | None:
    """Why no call can be made, known before any read: no key for the model (the
    client is a fake, or refuses every call). None when a call can be made."""
    if isinstance(_client(), FakeLLMClient):
        return f"no key for {settings.conflict_resolver_model}"
    return None


async def judge(new: cr.Note, peers: list[cr.Note]) -> tuple[dict[str, cr.PeerVerdict], str]:
    """One call over the cluster: ({peer memory_id: verdict}, the model that answered).
    Never answered by the fallback model: the thresholds are this model's. Raises
    `ModelUnavailable` when the provider refuses the model or the key, `Unjudgeable`
    when it refuses this request, `Unanswered` when the answer has nothing usable even
    with twice the room, and any other failure as it came."""
    llm = _client()
    if isinstance(llm, FakeLLMClient):
        # No key for the model: the client is a fake, or refuses every call. The rows stay owed.
        raise ModelUnavailable(f"no key for {settings.conflict_resolver_model}")
    cap = cr.max_output_tokens(len(peers))

    async def ask(max_tokens: int) -> tuple[Any, dict[str, cr.PeerVerdict]]:
        res = await llm.complete(
            cr.SYSTEM_PROMPT,
            cr.user_prompt(new, peers),
            max_tokens=max_tokens,
            response_format=cr.RESPONSE_FORMAT,
        )
        if str(getattr(res, "stop_reason", "") or "") in _CUT:
            return res, {}  # a cut JSON answer parses to nothing
        return res, cr.parse_verdicts(str(getattr(res, "text", "") or ""), peers)

    try:
        with llm_stage("conflict_resolver"):
            res, verdicts = await ask(cap)
            if len(verdicts) < len(peers):
                # Cut at the cap, malformed, or a peer left out: once more, with room.
                try:
                    again, more = await ask(2 * cap)
                except (ProviderUnavailableError, httpx.HTTPError, TimeoutError, ModelCallRefused):
                    if not verdicts:
                        raise
                    again, more = res, {}  # the first answer stands; what it left out waits
                if len(more) > len(verdicts):
                    res, verdicts = again, more
    except httpx.HTTPStatusError as e:
        status, reason = e.response.status_code, str(e).splitlines()[0]
        if status in (401, 403, 404):
            raise ModelUnavailable(reason) from e
        if 400 <= status < 500:
            raise Unjudgeable(reason) from e
        # A status the client does not retry (501, 505, a 3xx): the row stays owed. What its
        # retries could not clear arrives as ProviderUnavailableError, past this handler.
        raise
    if not verdicts:
        raise Unanswered(f"nothing usable in two answers (output cap {2 * cap} tokens)")
    return verdicts, str(getattr(res, "model", "") or settings.conflict_resolver_model)


async def _head(org: str, namespace: str, memory_id: str, *, selected: Any | None = None) -> Any:
    return await memory_repo.get_by_id(
        memory_id,
        org=org,
        namespace=namespace,
        scope=WHOLE_NAMESPACE,
        fresh=True,
        strong=True,
        at_key=queue.key_identity(selected) if selected is not None else None,
    )


def _live(row: Any) -> bool:
    """Whether a row is live: not retired or deleted, not expired, its fact not ended."""
    return (
        row is not None
        and str(row.status) in _LIVE
        and row.tombstoned_at is None
        and not memory_stage.row_ended(row)
    )


def _eligible(row: Any) -> bool:
    """Whether a row may be judged or acted on: live and not labelled 'high' (the rule
    `_PEER_ROWS_SQL` applies to peers). The content hash does not cover the label, so this
    is read every time."""
    return _live(row) and str(row.sensitivity or "") != "high"


def _holds(row: Any, namespace: str, sha: str) -> bool:
    """Whether a re-read row is still the eligible write that was judged."""
    return (
        _eligible(row) and str(row.namespace) == namespace and str(row.content_sha256 or "") == sha
    )


def _field(r: Any, name: str) -> Any:
    return r.get(name) if isinstance(r, Mapping) else getattr(r, name, None)


def _needs_pair_history(row: Any, peer: Any) -> bool:
    """A key exception needs two distinct, nonempty keys."""
    key = getattr(row, "memory_key", None)
    other = _field(peer, "memory_key")
    return key is not None and other is not None and (key == other or not key or not other)


class AssertionOrder(NamedTuple):
    """`_assertion_order`'s answer: {memory_id: (when its statement holds, when its value
    was first asserted)}, in wall-clock ns, and the rows' Undos."""

    when: dict[str, tuple[int, int]]
    undos: list[queue.Undo]
    kept: frozenset[tuple[str, str]] = frozenset()


async def _assertion_order(org: str, namespace: str, rows: list[Any]) -> AssertionOrder:
    """The `AssertionOrder` of rows (`MemoryRow`s or peer dicts). Finer than the
    second, and a metadata write (touch, pin, tags) keeps the hash, so it does not move a
    row. An explicit valid_at earlier than the assertion moves it back: the fact held
    then."""
    keys = [(str(_field(r, "memory_id")), str(_field(r, "content_sha256") or "")) for r in rows]
    # If a pair cannot have a key exception, removing both flags can
    # itself be a decision to keep the values.
    sessions = [
        str(_field(peer, "memory_id"))
        for peer in rows[1:]
        if _needs_pair_history(rows[0], peer) and not _linked(rows[0], peer)
    ]
    if sessions:
        found = await queue.asserted_versions(
            org, namespace, keys, sessions=[keys[0][0], *sessions]
        )
    else:
        found = await queue.asserted_versions(org, namespace, keys)
    out: dict[str, tuple[int, int]] = {}
    for r in rows:
        mid = str(_field(r, "memory_id"))
        # A row the history does not hold: its current version.
        asserted = found.asserted.get(mid, int(_field(r, "version") or 0))
        holds = asserted
        valid = _field(r, "valid_at")
        if isinstance(valid, datetime):
            holds = min(holds, calendar.timegm(valid.utctimetuple()) * 1_000_000_000)
        out[mid] = (holds, asserted)
    return AssertionOrder(out, found.undos, found.kept)


@dataclass
class Retired:
    """A retirement that landed: its follow intent, its record's entries, its agent."""

    intent: str
    retired: list[dict[str, Any]]
    agent: str


async def _retire(
    org: str, namespace: str, row: Any, peer: Any, *, why: Mapping[str, str]
) -> Retired | None:
    """Supersede `peer` (stated first) behind the judged row `row`; what `_after_retire`
    records and follows, or None. The record and the follow are owed to the repair
    before the supersede commits (FOLLOW_OWED, acted on only while the loser is retired
    behind the winner) and resolved once both land. No intent, no retirement. `why`: the
    judge's verdict, confidence, model and prompt version, kept on each retired entry for
    the audit record."""
    from server.memory.app.auto_resolution import CONFLICT_RESOLVER, retired_entry
    from server.memory.app.conflicts import apply_refines
    from server.memory.app.projection_failures import FOLLOW_OWED, record_projection_failure

    loser, winner = peer, row
    loser_sha = str(loser.content_sha256 or "")
    pair = (str(loser.memory_id), str(winner.memory_id))
    entry = retired_entry(
        loser,
        superseded_by=pair[1],
        superseded_by_key=str(winner.memory_key),
        label=cr.UPDATE,
        **why,
    )
    intent = await record_projection_failure(
        org=org,
        namespace=namespace,
        agent=str(winner.agent),
        projection=FOLLOW_OWED,
        source_operation=f"worker.{CONFLICT_RESOLVER}",
        source_resource_id=f"{CONFLICT_RESOLVER}:{pair[1]}",
        error="conflict_resolver: retirement to follow",
        payload={"pairs": [list(pair)], "retired": [entry], "reason": CONFLICT_RESOLVER},
        user_id=str(loser.user_id),
    )
    into: dict[str, list[dict[str, Any]]] = {}
    await apply_refines(
        org=org,
        namespace=namespace,
        new_memory_id=str(winner.memory_id),
        new_memory_key=str(winner.memory_key),
        refined_peers=[conflict_peer(loser)],
        record_into=into,
        expected_sha256=str(winner.content_sha256 or ""),
        expected_version=winner.version,
        # Allow both can land after the exception read. It changes the
        # peer's version even when the reviewed text stays the same.
        skip_peer=lambda head: (
            str(head.content_sha256 or "") != loser_sha or head.version != loser.version
        ),
        reason=CONFLICT_RESOLVER,
    )
    retired = [{**r, "label": cr.UPDATE, **why} for r in into.get(CONFLICT_RESOLVER, [])]
    if not retired:
        # Nothing tracked does not mean nothing landed (a lost response): the head says.
        head = await _head(org, namespace, pair[0], selected=loser)
        if head is None or (head.status, str(head.superseded_by)) != ("superseded", pair[1]):
            if _holds(head, namespace, loser_sha):
                intent_marks.resolve_soon(org, [intent])  # still live as judged: none landed
            return None  # otherwise the repair decides
        retired = [entry]
    return Retired(intent=intent, retired=retired, agent=str(winner.agent))


async def _after_retire(org: str, namespace: str, done: Retired) -> None:
    """The retirement's record and follow, outside the keys' locks: neither writes a
    memory row."""
    from server.memory.app.auto_resolution import (
        CONFLICT_RESOLVER,
        follow_pairs,
        record_auto_supersessions,
    )

    try:
        erasing = await queue.under_erasure(org)
    except Exception as e:  # noqa: BLE001 — the intent stays for the repair
        log.warning("conflict_resolver: erasure check failed, follow left for the repair: %s", e)
        return
    if erasing:
        return  # the intent stays; the repair replays it once the erasure is over
    recorded = await record_auto_supersessions(  # the intent's id: the repair finds it
        org=org,
        namespace=namespace,
        retired=done.retired,
        reason=CONFLICT_RESOLVER,
        request_id=done.intent,
    )
    pairs = [(str(r["memory_id"]), str(r["superseded_by"])) for r in done.retired]
    # The retired row's user goes on any failure the follow records; what it leaves is
    # the repair's, which holds the pairs as the follow intent.
    user_id = str(done.retired[0].get("user_id") or "") if done.retired else ""
    scope = ProjectionScope(org=org, namespace=namespace, agent=done.agent, user_id=user_id)
    if not await follow_pairs(scope, pairs, "conflict_resolver") and recorded:
        # No longer owed: resolved in the next batched mark with every other writer's.
        intent_marks.resolve_soon(org, [done.intent])


def _linked(row: Any, peer: Any) -> bool:
    """A pair can appear on only one side. A selected peer is a mapping."""
    return str(_field(peer, "memory_id")) in row.conflict_with or str(row.memory_id) in (
        _field(peer, "conflict_with") or ()
    )


def _kept_sessions(row: Any, peer: Any, kept: frozenset[tuple[str, str]] = frozenset()) -> bool:
    """A third claim can put two settled memories back in the queue."""
    if not _needs_pair_history(row, peer):
        return False
    a, b = str(row.memory_id), str(_field(peer, "memory_id"))
    if not _linked(row, peer):
        return (a, b) in kept
    return (
        b in row.conflict_with
        and a in (_field(peer, "conflict_with") or ())
        and (row.status == "active" or _field(peer, "status") == "active" or (a, b) in kept)
    )


def _flagged_together(row: Any, peer: Any) -> bool:
    return (
        row.status == "conflicted"
        and _field(peer, "status") == "conflicted"
        and str(_field(peer, "memory_id")) in row.conflict_with
        and str(row.memory_id) in (_field(peer, "conflict_with") or ())
    )


async def _flag(org: str, row: Any, peer: Any) -> bool:
    from server.memory.app.conflicts import mark_peers_conflicted

    if _flagged_together(row, peer):
        # Already on the review queue together; the peer keeps its own mark. The pair
        # still goes in the audit row, where the Review queue reads the verdict.
        return True
    landed = await mark_peers_conflicted(
        org=org,
        new_memory_id=str(row.memory_id),
        peer_ids=[str(peer.memory_id)],
        expected_sha256=str(row.content_sha256 or ""),
        peer_sha256={str(peer.memory_id): str(peer.content_sha256 or "")},
        guard_versions={str(r.memory_id): r.version for r in (row, peer)},
        namespace=row.namespace,
    )
    if landed != "conflict":
        return False
    # The pair is judged: the peer's flag is not an unjudged one to re-check, the other
    # way round, next pass. A peer still owed its own turn keeps its mark.
    await queue.stamp_judged(_queue_key(org, peer), keep_owed=True)
    return True


def _queue_key(org: str, row: Any) -> dict[str, Any]:
    """A memory row of `org` as the queue row `stamp_judged` takes."""
    cols = ("namespace", "agent", "user_id", "session_id", "memory_key", "version")
    return (
        {"org": org}
        | {c: getattr(row, c) for c in cols}
        | {
            "content_sha256": str(row.content_sha256 or ""),
            "applies_when": _field(row, "applies_when") or [],
        }
    )


async def _unlink(org: str, row: Any, *other_ids: str) -> bool:
    """Remove links left by expired or retired peers."""
    return await _remove_flags(org, row.namespace, {str(row.memory_id): (row, set(other_ids))})


async def _remove_flags(org: str, namespace: str, links: dict[str, tuple[Any, set[str]]]) -> bool:
    """Clear each listed link. A pair depends on both versions even if only
    one side still points at the other. A pinned event keeps its own links.
    A redacted head is not left out: the write takes nothing from the row's content,
    a flag left on it would keep it on the review queue, and the version written
    keeps its redaction."""
    from server.memory.app.conflicts import holds_content, judged_write

    def update(r: Any) -> dict[str, Any]:
        read, gone = links[str(r.memory_id)]
        _, version = judged_write(str(read.content_sha256 or ""))
        rest = [x for x in r.conflict_with if str(x) not in gone]
        cols: dict[str, Any] = {"conflict_with": rest, **version(r)}
        if r.status == "conflicted" and not rest:
            cols["status"] = "active"
        return cols

    def skip(r: Any) -> bool:
        read, gone = links[str(r.memory_id)]
        sha = str(read.content_sha256 or "")
        return (
            queue.key_identity(r) != queue.key_identity(read)
            or r.pinned
            or not gone & {str(x) for x in r.conflict_with}
            or bool(sha and not holds_content(r, sha))
        )

    written: list[dict[str, Any]] = []
    guards = {mid: read.version for mid, (read, _) in links.items()} if len(links) > 1 else None
    await protection_gate.rejudged_apart(
        lambda held: memory_repo.write_versions_by_ids(
            org,
            list(links),
            update,
            namespace=namespace,
            skip=lambda r: skip(r) or held(r),
            guard_versions=guards,
            strong=True,
            on_written=written.extend,
            judged=True,
        )
    )
    # The write mirrors this too; a row its mirror failed on is tried once more.
    active = [r for r in written if r.get("status") == "active"]
    if active:
        await memory_repo.mirror_status_to_embeddings(active, judged=True)
    return bool(written)


async def clear_retired_flag(org: str, namespace: str, winner_id: str, loser_id: str) -> None:
    """The winner's flag against the row it retired, for the replay of a retirement
    whose clear failed. Under the winner's key lock, as every resolver write."""
    from server.memory.store.key_write_lock import key_write_locks

    winner = await _head(org, namespace, winner_id)
    if winner is not None and loser_id in winner.conflict_with:
        async with key_write_locks.hold(org, namespace, *queue.key_identity(winner)):
            await _unlink(org, winner, loser_id)


async def _clear(org: str, row: Any, peer: Any) -> bool:
    a, b = str(row.memory_id), str(peer.memory_id)
    return await _remove_flags(org, row.namespace, {a: (row, {b}), b: (peer, {a})})


async def hold_review_keys(
    stack: AsyncExitStack, org: str, namespace: str, rows: Sequence[Any]
) -> None:
    """Take each key once in lock-name order, including across pairs in an import."""
    from server.memory.store.key_write_lock import key_write_locks, lock_name

    keys = sorted(
        {queue.key_identity(row) for row in rows},
        key=lambda k: lock_name(org, namespace, *k),
    )
    for k in keys:
        await stack.enter_async_context(key_write_locks.hold(org, namespace, *k, for_review=True))


@asynccontextmanager
async def _pair_locks(org: str, namespace: str, row: Any, peer: Any) -> AsyncIterator[None]:
    async with AsyncExitStack() as stack:
        await hold_review_keys(stack, org, namespace, (row, peer))
        yield


@dataclass
class _ComparedTarget:
    """The row shown to the judge and the version its next comparison can still use."""

    row: Any
    version: int
    retry: set[str] = field(default_factory=set)

    def note_write(self, row: Any, head: Any, action: str, *, flag_cleared: bool) -> None:
        # A judged write lands at the version read + 1. Never adopt a version
        # from a different write, including a decision that kept the text.
        if not self.row.content_sha256 or row.version != self.version:
            return
        if (
            (action == cr.FLAG and not _flagged_together(row, head))
            or (action == cr.CLEAR and str(head.memory_id) in row.conflict_with)
            or flag_cleared
        ):
            self.version += 1


async def _settle_pair(
    org: str,
    namespace: str,
    judged: _ComparedTarget,
    peer: Mapping[str, Any],
    action: str,
    counts: Counts,
    *,
    why: Mapping[str, str],
    review_reason: str,
) -> dict[str, Any] | None:
    """Recheck both rows and return their action or review reason for the audit.
    A key another write holds past the lock's wait raises PreconditionFailedError."""
    from server.core.ch import get_client
    from server.memory.store import conflicts as conflicts_repo

    # Re-read the settings after the judge call: a policy edit that landed during it wins.
    current = await conflicts_repo.namespace_write_row(org, namespace, ch=get_client())
    current_policy = current.get("default_conflict_policy")
    if current_policy == "append_only":
        return None
    if current_policy == "manual_review" and action == cr.RETIRE:
        action = cr.FLAG
    settled_why = dict(why) | {
        "captured_conflict_policy": str(current.get("captured_conflict_policy") or "manual_review"),
        "captured_conflict_confidence": str(current.get("captured_conflict_confidence") or 0.98),
    }
    async with _pair_locks(org, namespace, judged.row, peer):
        taken, retired = await _settle_locked_pair(
            org,
            namespace,
            judged,
            peer,
            action,
            counts,
            why=settled_why,
            review_reason=review_reason,
        )
    if retired is not None:
        await _after_retire(org, namespace, retired)
    return taken


def _can_flag_clear(row: Any, head: Any, confidence: float) -> bool:
    """A comparison that missed a dispute still has to meet the rules for a flag."""
    return confidence >= settings.memory_conflict_resolver_flag_confidence and not _cross_session(
        row, {"session_id": head.session_id}
    )


def _check_values(row: Any, head: Any, action: str, confidence: float) -> tuple[str, str]:
    """An explicit change can ask for review, never authorize retirement."""
    from server.memory.domain.conflicts import (
        compatible_bounds,
        current_claims,
        different_measured_amounts,
        different_restored_values,
        different_sites_only,
        different_targets,
        explicit_replacement,
        first_statement,
        mixed_unit_change,
        opposing_decisions,
        opposite_signs,
        reading_change,
        same_change_elsewhere,
        separate_facts_reason,
        several_changes,
        shares_last_unit,
        updates_value,
        values_differ,
    )

    left = plain_claim(memory_repo.stored_value_text(row))
    right = plain_claim(memory_repo.stored_value_text(head))
    linked = _linked(row, head)
    if several_changes(left, right):
        if action in (cr.FLAG, cr.RETIRE) and different_sites_only(left, right):
            return cr.NOTHING, "different_locations"
        if action != cr.FLAG and same_change_elsewhere(left, right):
            if linked and action == cr.CLEAR:
                return cr.CLEAR, ""
            return cr.NOTHING, "different_targets"
        # No single judgement covers both claims. Keep existing links,
        # and let a person consider a proposed replacement.
        return (cr.FLAG if action in (cr.FLAG, cr.RETIRE) else cr.NOTHING), "different_targets"
    a, b = current_claims(left, right)
    reason = separate_facts_reason(left, right)
    # Two different targets block an automatic overwrite. Only a
    # confident unrelated verdict releases a flag already under review.
    if not reason and different_targets(a, b):
        reason = "different_targets"
    if reason:
        if action == cr.CLEAR and linked:
            return cr.CLEAR, ""
        return cr.NOTHING, reason
    # A change such as “from 12 to 40ms” lends its last unit to both
    # amounts. Check explicit conversions before comparing just the current readings.
    mixed = mixed_unit_change(left, right) if (a, b) != (left, right) else None
    reading = mixed or reading_change(a, b)
    if reading == "different_values" and (mixed or not shares_last_unit(left, right, a, b)):
        # One amount can be a conversion or an error. Keep both records for review.
        if not linked and (action != cr.CLEAR or _can_flag_clear(row, head, confidence)):
            return cr.FLAG, "different_values"
        return cr.NOTHING, "different_values"
    bounds = compatible_bounds(left, right)
    if bounds and action != cr.CLEAR:
        return cr.NOTHING, "compatible_bounds"
    if bounds is False:
        # A minimum above the maximum needs review even under newest_wins.
        if action != cr.CLEAR or (not linked and _can_flag_clear(row, head, confidence)):
            return cr.FLAG, "inverted_bounds"
        return cr.NOTHING, "inverted_bounds"
    if action != cr.CLEAR:
        if (a == b and left != right) or reading == "same_current_value":
            return cr.NOTHING, "same_current_value"
        if action == cr.RETIRE and (
            reading == "different_targets"
            or ((a, b) != (left, right) and values_differ(left, right) and not values_differ(a, b))
        ):
            # Old amounts can differ while the rest of each note discusses another fact.
            return cr.NOTHING, "different_targets"
        return action, ""
    changed = (a, b) != (left, right)
    if not linked and not changed:
        return cr.NOTHING, ""
    replacement = changed and explicit_replacement(
        a, b, left, right, old_key=row.memory_key, new_key=head.memory_key
    )
    if linked:
        if (
            replacement
            or opposite_signs(a, b)
            or different_measured_amounts(a, b, old_key=row.memory_key, new_key=head.memory_key)
            or different_restored_values(a, b, old_key=row.memory_key, new_key=head.memory_key)
            or opposing_decisions(a, b, old_key=row.memory_key, new_key=head.memory_key)
            or updates_value(a, b, old_key=row.memory_key, new_key=head.memory_key)
            or (
                changed
                and updates_value(
                    first_statement(a),
                    first_statement(b),
                    old_key=row.memory_key,
                    new_key=head.memory_key,
                )
            )
        ):
            return cr.NOTHING, "different_values"
        return cr.CLEAR, ""
    # A comparison may be the only one the pair gets. Send an explicit
    # replacement back to a person even if the judge missed the handoff.
    if replacement and _can_flag_clear(row, head, confidence):
        return cr.FLAG, "different_values"
    return cr.NOTHING, ""


async def _allowed(org: str, namespace: str, row: Any, peer: Any) -> bool:
    """Allow both can land while the judge is comparing these rows."""
    from server.core.hashing import sha256_value_json
    from server.memory.domain.conflicts import pair_exempts
    from server.memory.store import conflicts as conflicts_repo

    kept = await conflicts_repo.allowed_pair(
        org, namespace, str(row.memory_key), str(peer.memory_key)
    )
    return kept is not None and pair_exempts(
        kept,
        sha256_value_json(memory_repo.stored_value_text(row)),
        sha256_value_json(memory_repo.stored_value_text(peer)),
    )


async def _current_pair(
    org: str, namespace: str, judged: _ComparedTarget, peer: Mapping[str, Any], counts: Counts
) -> tuple[Any, Any] | None:
    """Recheck the contents and protections under both key locks."""
    if str(peer["memory_id"]) == str(judged.row.memory_id):
        counts.skipped_changed += 1
        return None
    # memory.set takes no key lock, so a set can still land on the winner after this
    # re-read: the supersede (`apply_refines` with the judged hash) reads the winner again
    # and retires nothing once it holds another value.
    row, head = await asyncio.gather(
        _head(org, namespace, str(judged.row.memory_id), selected=judged.row),
        _head(org, namespace, str(peer["memory_id"]), selected=peer),
    )
    if (
        not (
            _holds(row, namespace, str(judged.row.content_sha256 or ""))
            and _holds(head, namespace, str(peer["content_sha256"]))
        )
        or judged_alone(row)
        or judged_alone(head)
    ):
        # Revised since, or retyped as a row judged alone, such as a definition or a
        # hypothesis (a type-only rewrite keeps the hash).
        counts.skipped_changed += 1
        return None
    if row.version != judged.version or head.version != peer["version"]:
        # A review can land during judgement. A key exception outlives
        # its links, while a decision about just these IDs needs the links checked.
        if not _needs_pair_history(row, head) and await _allowed(org, namespace, row, head):
            counts.skipped_no_action += 1
            return None
        counts.skipped_changed += 1
        if not _linked(judged.row, peer) or (
            _linked(row, head)
            and (row.status == "conflicted" or head.status == "conflicted")
            and not _kept_sessions(row, head)
        ):
            # A new date or scope can keep both hashes without queuing either key.
            judged.retry.add(str(head.memory_id))
        return None
    leaves = await protection_gate.skipper(org, namespace, "retire")
    if row.pinned or head.pinned or leaves(row) or leaves(head):
        counts.skipped_pinned += 1
        return None
    # Right before the write: an erasure requested meanwhile deletes what this writes.
    if await queue.under_erasure(org):
        return None
    return row, head


async def _write_pair_action(
    org: str, namespace: str, row: Any, head: Any, action: str, why: Mapping[str, str]
) -> tuple[bool, Retired | None]:
    """Whether the action landed and any retirement to finish outside the locks."""
    if action == cr.RETIRE:
        retired = await _retire(org, namespace, row, head, why=why)
        return retired is not None, retired
    if action == cr.FLAG:
        return await _flag(org, row, head), None
    return await _clear(org, row, head), None


def _explain_open_pair(row: Any, head: Any, counts: Counts, reason: str) -> dict[str, Any] | None:
    counts.skipped_no_action += 1
    if not _flagged_together(row, head):
        return None
    return {"action": cr.NOTHING, "reason": reason}


async def _settle_locked_pair(
    org: str,
    namespace: str,
    judged: _ComparedTarget,
    peer: Mapping[str, Any],
    action: str,
    counts: Counts,
    *,
    why: Mapping[str, str],
    review_reason: str,
) -> tuple[dict[str, Any] | None, Retired | None]:
    """Act on one pair's verdict as both rows stand under their key locks."""
    current = await _current_pair(org, namespace, judged, peer, counts)
    if current is None:
        return None, None
    row, head = current
    if review_reason:
        # A lower threshold during the call cannot turn an explanation into a retirement.
        return _explain_open_pair(row, head, counts, review_reason), None
    # The captured policy only adds retirements: a pair it does not retire keeps the
    # general policy's action, so a build that ignores it settles no more than this one.
    general = action
    captured_update = action in (cr.FLAG, cr.NOTHING) and _captured_update(why, row, head)
    if captured_update:
        action = cr.RETIRE
        why = dict(why) | {
            "applied_policy": "captured_resolver_update",
            "winner_capture_origin": str(row.capture_origin),
            "retired_capture_origin": str(head.capture_origin),
        }
    elif action == cr.NOTHING:
        # Only an update below the general threshold can reach this capture check.
        return _explain_open_pair(row, head, counts, "low_confidence"), None
    action, reason = _check_values(row, head, action, float(why.get("judge_confidence", "0")))
    if action == cr.NOTHING:
        if not reason:
            return None, None
        counts.skipped_no_action += 1
        return {"action": cr.NOTHING, "reason": reason}, None
    if action in (cr.RETIRE, cr.FLAG):
        settled_action = await _ordered_pair_action(org, namespace, row, head, action)
        if settled_action is None:
            counts.skipped_no_action += 1
            return None, None
        action = settled_action
    # The judged row's source ranks below the peer's: nothing retires, a person decides.
    outranked = action == cr.RETIRE and await _outranked(org, namespace, row, head)
    if outranked:
        action = cr.FLAG
    if captured_update and action != cr.RETIRE:
        captured_update = outranked = False
        action = general
        if action == cr.NOTHING:
            return _explain_open_pair(row, head, counts, "low_confidence"), None
    done, retired = await _write_pair_action(org, namespace, row, head, action, why)
    if not done:
        # A write can lose the race after our locked read. An unrelated
        # verdict with no links had nothing to write in the first place.
        if action != cr.CLEAR or _linked(row, head):
            await _current_pair(org, namespace, judged, peer, counts)
        return None, None
    _count_action(counts, action, row, head)
    taken: dict[str, Any] = {"action": action}
    if reason:
        taken["reason"] = reason
    if captured_update:
        taken["applied_policy"] = "captured_resolver_update"
        taken["retired_capture_origin"] = str(head.capture_origin)
    if outranked:
        taken["reason"] = await _record_outranked(org, namespace, row, head)
    if action == cr.RETIRE and str(head.memory_id) in row.conflict_with:
        # The pair is settled: the winner's flag against the row it retired goes too,
        # or it stays on the review queue, stamped and never re-checked.
        taken["flag_cleared"] = await _unlink(org, row, str(head.memory_id))
    judged.note_write(row, head, action, flag_cleared=bool(taken.get("flag_cleared")))
    return taken, retired


def _count_action(counts: Counts, action: str, row: Any, head: Any) -> None:
    if action == cr.RETIRE:
        counts.retired += 1
    elif action == cr.FLAG:
        # A pair already flagged together is audited for the Review queue, not flagged anew.
        if not _flagged_together(row, head):
            counts.flagged += 1
    else:
        counts.cleared += 1


async def _ordered_pair_action(
    org: str, namespace: str, row: Any, head: Any, action: str
) -> str | None:
    if await _allowed(org, namespace, row, head):
        return None
    # Read under the locks so a date corrected during judging can change the action.
    found = await _assertion_order(org, namespace, [row, head])
    if _kept_sessions(row, head, found.kept) or _undone(row, head, found.when, found.undos):
        return None
    if action == cr.RETIRE and (
        cr.same_fact_day(_dated_note(row, found.when), _dated_note(head, found.when))
        or found.when[str(head.memory_id)] >= found.when[str(row.memory_id)]
    ):
        return cr.FLAG
    return action


def _captured_update(why: Mapping[str, str], row: Any, head: Any) -> bool:
    """Whether the namespace's captured policy retires `head` for the judged `row`."""
    if why.get("captured_conflict_policy") != "resolver_update":
        return False
    return cr.captured_update_eligible(
        policy=why.get("captured_conflict_policy", ""),
        verdict=why.get("judge_verdict", ""),
        confidence=float(why.get("judge_confidence", "0")),
        threshold=float(why.get("captured_conflict_confidence", "1")),
        same_entity=why.get("judge_same_entity") == "true",
        same_attribute=why.get("judge_same_attribute") == "true",
        winner_origin=str(row.capture_origin),
        retired_origin=str(head.capture_origin),
        winner_agent=str(row.agent),
        retired_agent=str(head.agent),
        winner_user_id=str(row.user_id),
        retired_user_id=str(head.user_id),
        cross_session=_cross_session(
            row, {"agent": str(head.agent), "session_id": str(head.session_id)}
        ),
    )


async def _outranked(org: str, namespace: str, row: Any, peer: Any) -> bool:
    """Whether `peer`'s standing is above the judged row's, which would retire it
    (`server.memory.domain.standing`)."""
    from server.memory.app import standing as row_standing
    from server.memory.domain import standing

    successor = await row_standing.as_successor(row, org=org, namespace=namespace)
    return standing.outranks(standing.of_row(peer), successor)


async def _record_outranked(org: str, namespace: str, row: Any, peer: Any) -> str:
    """The record of a retirement refused for standing, once the pair is flagged; the
    reason, for the judged row's audit pair."""
    from server.memory.app import auto_resolution as ar

    kept = ar.kept_entry(peer, successor=str(row.memory_id), successor_key=str(row.memory_key))
    await ar.record_refusals(org=org, namespace=namespace, kept=[kept], path=ar.CONFLICT_RESOLVER)
    return ar.LOWER_STANDING_SUCCESSOR


def _dated_note(r: Any, when: Mapping[str, tuple[int, int]]) -> cr.Note:
    """`r` as the prompt dates it (its value aside), from the order read under the locks."""
    mid = str(r.memory_id)
    written = cr.written_at(when.get(mid, (0, 0))[0], r.valid_at)
    return cr.Note(mid, str(r.memory_key), "", written=written, dated=r.valid_at is not None)


def _undone(
    row: Any, head: Any, order: Mapping[str, tuple[int, int]], undos: list[queue.Undo]
) -> bool:
    """Whether a person's Undo of a retirement between the two rows (`MemoryRow`s or peer
    dicts) still stands: a person's decision outranks the model's."""
    for loser, winner in ((head, row), (row, head)):
        lost, won = str(_field(loser, "memory_id")), str(_field(winner, "memory_id"))
        undone = (lost, won, str(_field(loser, "content_sha256") or ""))
        if any(
            (u.memory_id, u.superseded_by, u.content_sha256) == undone
            and order[won][1] < u.version
            and order[lost][1] < u.version
            for u in undos
        ):
            return True
    return False


async def _audit(
    org: str, namespace: str, row: Any, acted: list[dict[str, Any]], model: str
) -> None:
    """Record ids, hashes and verdicts for actions and the flags left for a reviewer."""
    from server.observability import audit

    await audit.emit(
        AUDIT_EVENT,
        org=org,
        namespace=namespace,
        actor="process:loom",
        subject={
            "memory_id": str(row.memory_id),
            "content_sha256": str(row.content_sha256 or ""),
            "model": model,
            "prompt_version": cr.PROMPT_VERSION,
            "pairs": acted,
        },
    )


async def _current(q: Mapping[str, Any]) -> Any:
    """The queue row's memory row, read strongly by its full identity."""
    key = (
        str(q["org"]),
        str(q["namespace"]),
        str(q["agent"]),
        str(q["user_id"]),
        str(q["session_id"]),
        str(q["memory_key"]),
    )
    rows = await memory_repo.memory_rows_by_identity_keys([key], sequential=True)
    return rows.get(key)


async def _reviewable_peers(
    org: str, row: Any, cluster: queue.Cluster, flagged: frozenset[str]
) -> tuple[Any, list[dict[str, Any]]]:
    """Filter the selected peers and recheck the target before a model call.
    A flagged peer missing from the current snapshot holds the row back."""
    peers = await memory_repo.served_rows(cluster.peers)
    behind = {str(p["memory_id"]) for p in cluster.peers} - {str(p["memory_id"]) for p in peers}
    if behind & flagged:
        raise PeerBehind()
    # Even an empty selection belongs to the scope that produced it. A
    # metadata edit can widen that scope without changing the write hash.
    return await _still_unprotected(org, row, peers)


async def resolve_row(
    q: Mapping[str, Any],
    *,
    policy: str,
    counts: Counts,
    shown: frozenset[str] = frozenset(),
    captured_policy: str = "manual_review",
    captured_confidence: float = 0.98,
) -> frozenset[str] | None:
    """Judge one queue row, act on its pairs and stamp it judged; a provider failure
    raises and the row stays owed. Returns None once stamped (or skipped), else the ids
    it was judged against while it stays owed. `shown`: the peers its earlier attempts
    were judged against, which give their places to the others."""
    org, namespace, sha = str(q["org"]), str(q["namespace"]), str(q.get("content_sha256") or "")
    row = await _current(q)
    # The answer hash alone does not identify the vector used to select peers.
    cues = q.get("applies_when") or []
    if row is not None and (
        (sha and str(row.content_sha256 or "") != sha)
        or (_field(row, "applies_when") or []) != cues
    ):
        counts.skipped_changed += 1
        return None
    if row is not None and memory_stage.is_distilled_event(row.source_trace):
        # An event distilled from a run disputes nothing: it is never judged, whatever the
        # namespace's policy, and every pair it is in is released, however it was flagged
        # or judged before. Stamped released, so a pair it keeps (a pinned row's) stays
        # for a person and the row is not read again.
        try:
            await _release_dead_flags(org, namespace, row, counts)
            await _release_event_pairs(org, namespace, row, row.conflict_with, counts)
        except PreconditionFailedError:
            counts.skipped_changed += 1  # a key is busy: the row is read again
            return None
        await queue.stamp_judged(q, mark=queue.RELEASED_MARK)
        return None
    if q.get("event_arm"):
        # Read by the recheck's arm for judged events: its vector row looks like an
        # event's and its memory row is not one. Never judged again.
        await queue.stamp_judged(q, mark=queue.RELEASED_MARK)
        return None
    if not _eligible(row) or policy == "append_only":
        await queue.stamp_judged(q)
        return None
    leaves = await protection_gate.skipper(org, namespace, "retire")
    if row.pinned or leaves(row):
        counts.skipped_pinned += 1
        await queue.stamp_judged(q)
        return None
    if row.conflict_with:
        cleared = counts.cleared
        try:
            await _release_dead_flags(org, namespace, row, counts)
            events = await queue.event_flags(org, namespace, queue.key_identity(row))
            if events:
                await _release_event_pairs(org, namespace, row, events, counts)
        except PreconditionFailedError:
            counts.skipped_changed += 1  # a key is busy: the row stays owed
            return None
        if counts.cleared != cleared:
            # Select peers against the version left by our own cleanup.
            fresh = await _head(org, namespace, str(row.memory_id), selected=row)
            if (
                not _holds(fresh, namespace, str(row.content_sha256 or ""))
                or (_field(fresh, "applies_when") or []) != cues
                or fresh.pinned
                or leaves(fresh)
                or memory_stage.is_distilled_event(fresh.source_trace)
            ):
                counts.skipped_changed += 1
                return None
            row = fresh
    if judged_alone(row):
        # A definition, requirement, hypothesis, experiment or proven query is judged
        # against no row under another key: the resolver never judges one, however it was
        # queued (its dead flags are released above, as for any row).
        await queue.stamp_judged(q)
        return None
    # An undecided row disputes nothing: with no flag it is owed nothing (N-1 marked it),
    # and with one it is judged against its flagged peers alone, so a flag set before is
    # still judged and no new pair is.
    undecided = memory_stage.row_stage(row) == "undecided"
    if undecided and not row.conflict_with:
        await queue.stamp_judged(q)
        return None
    flagged = frozenset(str(x) for x in row.conflict_with)
    # The queued vector can predate a type correction that kept the text.
    cluster = await queue.cluster_peers(
        dict(q, memory_type=row.memory_type, memory_id=str(row.memory_id)),
        floor=float(settings.memory_conflict_resolver_min_similarity),
        limit=int(settings.memory_conflict_resolver_max_peers),
        prefer=flagged,
        shown=shown,
        only_flagged=undecided,
        scope_id=fact_scope.scope_id(row.tags, row.session_id),
    )
    fresh, peers = await _reviewable_peers(org, row, cluster, flagged)
    if fresh is not None and (
        fresh.version != row.version or (_field(fresh, "applies_when") or []) != cues
    ):
        # The selection used the previous scope, stage and links.
        counts.skipped_changed += 1
        return None
    row = fresh
    if row is not None and peers:
        unanswered, retry = await _judge_and_act(
            org,
            namespace,
            row,
            peers,
            policy=policy,
            counts=counts,
            captured_policy=captured_policy,
            captured_confidence=captured_confidence,
        )
        if retry or unanswered & {str(x) for x in row.conflict_with} or cluster.flags_left:
            # Count this call against the attempt limit. A peer that changed
            # still needs its place, even if other pairs could be settled.
            return frozenset(str(p["memory_id"]) for p in peers) - retry
    await queue.stamp_judged(q)  # under erasure it writes nothing: the row stays owed
    return None


async def _release_dead_flags(org: str, namespace: str, row: Any, counts: Counts) -> None:
    """Clear the row's flags against rows that are no longer live (retired, rejected,
    deleted, expired). Such a peer never joins a cluster, so no judgement clears its flag
    and the row would stay on the review queue. Under the row's key lock, with the audit
    row a clear writes."""
    from server.memory.store.key_write_lock import key_write_locks

    dead = await queue.dead_flags(org, namespace, queue.key_identity(row))
    if not dead:
        return
    async with key_write_locks.hold(org, namespace, *queue.key_identity(row)):
        head = await _head(org, namespace, str(row.memory_id), selected=row)
        if not _holds(head, namespace, str(row.content_sha256 or "")) or head.pinned:
            return
        if await queue.under_erasure(org) or not await _unlink(org, head, *dead):
            return
    counts.cleared += len(dead)
    acted = [{"peer_id": x, "action": cr.CLEAR, "reason": "peer_not_live"} for x in dead]
    if not await queue.under_erasure(org):
        await _audit(org, namespace, head, acted, "")


async def _release_event_pairs(
    org: str, namespace: str, row: Any, peer_ids: Sequence[Any], counts: Counts
) -> None:
    """Clear the pairs of `row` and each flagged peer in `peer_ids`, pairs with an event
    distilled from a run in them, both sides: the event disputes nothing, so no judgement
    settles such a pair, and left alone both rows stay `conflicted` on the review queue.
    Pair by pair under both keys' locks, both rows read again there; a peer no longer live
    is left to `_release_dead_flags`, and a pinned row keeps its flags, as `_unlink` keeps
    them. The clears write one audit row, against the head the last was written under;
    when a later pair stops or fails, the pairs done still get it. Each pair runs to its
    end through a cancellation (the pass deadline, a shutdown), as a verdict's pairs do:
    a cancellation after the clear must still leave the audit row. Between
    pairs the release stops, and the event's next turn goes on."""
    sha = str(row.content_sha256 or "")
    acted: list[dict[str, Any]] = []
    written = row

    async def release(peer: Any) -> bool:
        """Clear one pair; False once `row` no longer holds or an erasure began."""
        nonlocal written
        peer_id = str(peer.memory_id)
        async with _pair_locks(org, namespace, row, peer):
            head = await _head(org, namespace, str(row.memory_id), selected=row)
            peer = await _head(org, namespace, peer_id, selected=peer)
            if not (
                _live(head)
                and str(head.namespace) == namespace
                and str(head.content_sha256 or "") == sha
            ):
                return False
            if await queue.under_erasure(org):
                return False
            # A peer no longer live, or a pair rewritten with no event in it since its flag
            # was read (the pair is judged), is left.
            event = memory_stage.is_distilled_event
            if (
                _live(peer)
                and (event(head.source_trace) or event(peer.source_trace))
                and await _clear(org, head, peer)
            ):
                written = head
                counts.cleared += 1
                acted.append({"peer_id": peer_id, "action": cr.CLEAR, "reason": "disputes_nothing"})
        return True

    try:
        for peer_id in [str(x) for x in peer_ids]:
            peer = await _head(org, namespace, peer_id)
            if not _live(peer):
                continue
            if not await shielded.to_its_end(release(peer), name="conflict_resolver.release"):
                break
    except BaseException:
        # The pairs done still get their audit row, and the error raised is the one that
        # stopped them, not one from the audit.
        try:
            await _audit_unless_erasing(org, namespace, written, acted, "")
        except Exception as e:  # noqa: BLE001 — the pairs' own failure is raised below
            log.warning("conflict_resolver: audit after a failed release not written: %s", e)
        raise
    await _audit_unless_erasing(org, namespace, written, acted, "")


async def _still_unprotected(
    org: str, row: Any, peers: list[dict[str, Any]]
) -> tuple[Any, list[dict[str, Any]]]:
    """The row and its peers re-read right before the prompt is built: a row relabelled
    'high' since it was read (same bytes, same hash) is never sent, nor one whose value
    or key holds a high shape the sweep has not labelled yet. (None, []) when the
    judged row is no longer eligible, holds one or is now judged alone (it is stamped
    judged, with no model call); such a peer is dropped."""
    fresh = await _head(org, str(row.namespace), str(row.memory_id), selected=row)
    if not _holds(fresh, str(row.namespace), str(row.content_sha256 or "")):
        return None, []
    if judged_alone(fresh):  # retyped as one since it was queued: never judged
        return None, []
    if _reads_high(fresh.value, fresh.memory_key):
        return None, []
    high = await queue.protected_ids(org, str(row.namespace), [str(p["memory_id"]) for p in peers])
    return fresh, [
        p
        for p in peers
        if str(p["memory_id"]) not in high and not _reads_high(p["value"], p["memory_key"])
    ]


def _reads_high(value: Any, memory_key: Any) -> bool:
    """A high shape in the value or the key: the prompt shows both."""
    return value_reads_high(value) or reads_high(str(memory_key))


def _action(
    v: cr.PeerVerdict, policy: str, new: cr.Note, peer: cr.Note | None, *, cross_session: bool
) -> str:
    from server.memory.domain.conflicts import (
        canonical,
        current_claims,
        explicit_replacement,
        opposing_decisions,
        updates_value,
    )

    # A judge can recognize a change and miss the shared property.
    # The words in the two claims can only ask for review.
    if (
        v.verdict in (cr.CONTRADICTION, cr.UPDATE)
        and not (v.same_entity and v.same_attribute)
        and not cross_session
        and peer is not None
        and v.confidence
        >= max(
            settings.memory_conflict_resolver_flag_confidence,
            settings.memory_conflict_resolver_clear_confidence,
        )
    ):
        a, b = current_claims(peer.value, new.value)
        if explicit_replacement(
            a, b, peer.value, new.value, old_key=peer.memory_key, new_key=new.memory_key
        ):
            return cr.FLAG
        if v.verdict == cr.CONTRADICTION and opposing_decisions(
            peer.value, new.value, old_key=peer.memory_key, new_key=new.memory_key
        ):
            return cr.FLAG
        if (
            v.verdict == cr.CONTRADICTION
            and v.same_entity
            and canonical(peer.value).rpartition(" ")[0] == canonical(new.value).rpartition(" ")[0]
            and updates_value(
                peer.value, new.value, old_key=peer.memory_key, new_key=new.memory_key
            )
        ):
            return cr.FLAG
    return cr.action_for(
        v,
        policy=policy,
        retire_at=float(settings.memory_conflict_resolver_retire_confidence),
        clear_at=float(settings.memory_conflict_resolver_clear_confidence),
        flag_at=float(settings.memory_conflict_resolver_flag_confidence),
        cross_session=cross_session,
        same_written=peer is not None and cr.same_fact_day(new, peer),
    )


def _cross_session(row: Any, peer: Mapping[str, Any]) -> bool:
    """A peer from another session of a subject with no real user: the anonymous user is
    one subject per agent (the cluster reads only its agent's rows), and an agent's
    sessions are separate tasks."""
    return is_anonymous_user(str(row.user_id)) and not same_session(
        str(peer["session_id"]), str(row.session_id)
    )


def notes_for(
    row: Any, peers: list[dict[str, Any]], holds: Mapping[str, int]
) -> tuple[cr.Note, list[cr.Note]]:
    """The judged row and its peers as the prompt shows them; `holds`: {memory_id: when its
    statement holds, in ns}, the order a retirement checks (`_assertion_order`)."""
    new = cr.Note(
        str(row.memory_id),
        str(row.memory_key),
        plain_claim(memory_repo.stored_value_text(row)),
        written=cr.written_at(holds.get(str(row.memory_id)), row.valid_at),
        dated=row.valid_at is not None,
    )
    notes = [
        cr.Note(
            str(p["memory_id"]),
            str(p["memory_key"]),
            plain_claim(str(p["value"])),
            p["similarity"],
            written=cr.written_at(holds.get(str(p["memory_id"])), p.get("valid_at")),
            dated=p.get("valid_at") is not None,
            session=cr.session_relation(
                str(row.agent), str(row.session_id), str(p["agent"]), str(p["session_id"])
            ),
        )
        for p in peers
    ]
    return new, notes


async def _judge_and_act(
    org: str,
    namespace: str,
    row: Any,
    peers: list[dict[str, Any]],
    *,
    policy: str,
    counts: Counts,
    captured_policy: str = "manual_review",
    captured_confidence: float = 0.98,
) -> tuple[set[str], set[str]]:
    """Return the peers left unanswered and the ones that changed during the call."""
    found = await _assertion_order(org, namespace, [row, *peers])
    # A retry for another peer must respect an earlier Undo or Allow both.
    settled = {
        str(p["memory_id"])
        for p in peers
        if _kept_sessions(row, p, found.kept) or _undone(row, p, found.when, found.undos)
    }
    counts.skipped_no_action += len(settled)
    peers = [p for p in peers if str(p["memory_id"]) not in settled]
    if not peers:
        return set(), set()
    new, notes = notes_for(row, peers, {mid: when for mid, (when, _) in found.when.items()})
    with customer.for_org(
        org,
        namespace=namespace,
        subject=subject_of(str(row.actor or "")),
        user_id=str(row.user_id),
    ):
        verdicts, model = await judge(new, notes)
    counts.judged += 1
    acting = asyncio.ensure_future(
        _act_on_verdicts(
            org,
            namespace,
            row,
            peers,
            verdicts,
            policy,
            counts,
            model,
            new,
            notes,
            captured_policy=captured_policy,
            captured_confidence=captured_confidence,
        )
    )
    try:
        retry = await asyncio.shield(acting)
    except asyncio.CancelledError:
        # A cancellation (the pass deadline, a shutdown) lets the pairs finish with
        # their records, follows and audit row, and the pass ends only after them.
        await asyncio.wait([acting])
        if not acting.cancelled() and acting.exception() is not None:
            # Nobody awaits it after the raise: logged here, or lost.
            log.warning("conflict_resolver: acting on a verdict failed: %r", acting.exception())
        raise
    except LeaseUnavailable:
        raise  # no lease store: the row stays owed and the pass stops
    except Exception as e:  # re-raised: a failure after the paid call is an attempt
        # A busy key included: the row stays owed until its attempts run out.
        raise JudgedThenFailed(f"{type(e).__name__}: {e}") from e
    return {str(p["memory_id"]) for p in peers} - set(verdicts), retry


def _review_reason(v: cr.PeerVerdict, cross_session: bool) -> str:
    """Why a valid answer left an open pair unchanged under the general policy."""
    if v.verdict in (cr.UPDATE, cr.CONTRADICTION):
        if cross_session:
            return "different_sessions"
        if not (v.same_entity and v.same_attribute):
            return "different_fact"
    return "low_confidence"


async def _act_on_verdicts(
    org: str,
    namespace: str,
    row: Any,
    peers: list[dict[str, Any]],
    verdicts: dict[str, cr.PeerVerdict],
    policy: str,
    counts: Counts,
    model: str,
    new: cr.Note,
    notes: list[cr.Note],
    *,
    captured_policy: str = "manual_review",
    captured_confidence: float = 0.98,
) -> set[str]:
    """Settle and audit the pairs, even if a later pair fails. Return the peers
    that need a new comparison. The prompt used `new` and `notes`."""
    shown = {n.memory_id: n for n in notes}
    judged = _ComparedTarget(row, row.version)
    acted: list[dict[str, Any]] = []
    try:
        for peer in peers:
            v = verdicts.get(str(peer["memory_id"]))
            if v is None:
                counts.skipped_no_action += 1
                continue
            cross = _cross_session(row, peer)
            note = shown.get(str(peer["memory_id"]))
            action = _action(v, policy, new, note, cross_session=cross)
            check_captured_floor = (
                captured_policy == "resolver_update"
                and v.verdict == cr.UPDATE
                and v.same_entity
                and v.same_attribute
                and v.confidence >= captured_confidence
                and action == cr.NOTHING
                and not cross
            )
            review_reason = ""
            if action == cr.NOTHING and not check_captured_floor:
                if not _flagged_together(row, peer):
                    counts.skipped_no_action += 1
                    continue
                review_reason = _review_reason(v, cross)
            why = {
                "judge_verdict": v.verdict,
                "judge_confidence": str(v.confidence),
                "judge_same_entity": str(v.same_entity).lower(),
                "judge_same_attribute": str(v.same_attribute).lower(),
                "judge_model": model,
                "judge_prompt_version": cr.PROMPT_VERSION,
                "captured_conflict_policy": captured_policy,
                "captured_conflict_confidence": str(captured_confidence),
            }
            taken = await _settle_pair(
                org, namespace, judged, peer, action, counts, why=why, review_reason=review_reason
            )
            if taken is not None:
                if taken["action"] == cr.FLAG and not (v.same_entity and v.same_attribute):
                    taken.setdefault("reason", "different_values")
                acted.append(
                    {"peer_id": str(peer["memory_id"]), **taken}
                    | {
                        "verdict": v.verdict,
                        "confidence": v.confidence,
                        "same_entity": v.same_entity,
                        "same_attribute": v.same_attribute,
                        "memory_sha256": str(row.content_sha256 or ""),
                        "peer_sha256": str(peer.get("content_sha256") or ""),
                    }
                )
    except BaseException:
        # The pairs done still get their audit row, and the error raised is the one that
        # stopped them, not one from the audit.
        try:
            await _audit_unless_erasing(org, namespace, row, acted, model)
        except Exception as e:  # noqa: BLE001 — the pairs' own failure is raised below
            log.warning("conflict_resolver: audit after a failed pair not written: %s", e)
        raise
    await _audit_unless_erasing(org, namespace, row, acted, model)
    return judged.retry


async def _audit_unless_erasing(
    org: str, namespace: str, row: Any, acted: list[dict[str, Any]], model: str
) -> None:
    if acted and not await queue.under_erasure(org):
        await _audit(org, namespace, row, acted, model)
