"""Capture review: whether a namespace is the caller's own, whose captures (session
memories waiting for review, `server.memory.domain.capture_review`) the `mine` listing
holds there and who else sees them, which texts a writer dropped in review before, and
which held rows a capture would replace.

A capture sent with `proposed` in a namespace that is the caller's own waits for its
writer's review (`extract.handler`), and there a writer keeps, drops and reopens the
captures it wrote (`proposals.decider_for`, rule (c)). Every path of capture review asks
`own`, never `namespace_is_own` directly, so they agree for the life of one cache entry.

A capture over a key that holds a fact, at the key or at a sibling key of its base key,
is moved to its own sibling key once per extraction (`rekey_held`), and the rows that
hold them are what it replaces. The keep and the listing read the current versions of
those rows the same way (`peer_heads`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from server.core.hashing import sha256_value
from server.core.ttl_cache import TtlCache
from server.memory.domain.capture_review import HOPS, base_key, is_sibling, sibling_key
from server.memory.domain.proposal_review import row_field
from server.memory.domain.temporal_sql import VALUE_STATUSES
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.api.models_bulk import _BulkSetEntry
    from server.memory.app.pipeline_state import WorkflowState
    from server.memory.store import MemoryRow

# (org, namespace, credential id, subject) -> True. A False is never kept.
_OWN: TtlCache[tuple[str, str, str, str], bool] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="memory.own_namespace", maxsize=10_000
)


def credential() -> tuple[str, str]:
    """The bound caller's credential, which `own` is decided for: its token id and
    subject, or '' and the single user with no token. Not the subject alone: a default
    `loom mint-token --subject ana` token and a `--user-token` share a subject, and only
    the second acts as ana."""
    from server.auth import context
    from server.auth.single_user import single_user_person

    auth = context.current_auth()
    if auth is None:
        return "", single_user_person()
    return auth.token_id, auth.subject or ""


async def own(org: str, namespace: str) -> bool:
    """Whether `namespace` is the bound caller's own (`namespace_is_own`), per
    `credential()`. A True is kept for grant_cache_ttl_seconds, the staleness a grant
    already has; a False, a failed read included, is read again on the next call, so a
    passing failure never sticks."""
    from server.auth import context
    from server.identity.app.namespace import namespace_is_own

    key = (org, namespace, *credential())
    if _OWN.get(key):
        return True
    if not await namespace_is_own(org, namespace, context.current_auth()):
        return False
    _OWN.put(key, True)
    return True


async def visible_to(org: str, namespace: str) -> str | None:
    """Whose captures a listing or a count of the namespace's proposals shows the bound
    caller besides every other proposal: None (all of them) where the namespace is the
    caller's own; else the caller's actor, so a capture waits unseen for its own writer
    ('' for a caller that writes as no one, who sees none)."""
    from server.memory.app.provenance import deciding_actor

    return None if await own(org, namespace) else deciding_actor()


async def rejected_before(ch: Any, input: Any, shas: list[str]) -> set[str]:
    """The hashes of `shas` the writing actor dropped in review before in the batch's
    namespace (`proposals.rejected_by`): such a text is not proposed again. Fail-open: an
    unread history proposes the text again, which its writer can drop again."""
    from server.memory.app.provenance import writer_actor
    from server.memory.store import proposals as proposals_repo
    from server.observability import degradations

    try:
        return await proposals_repo.rejected_by(
            ch, input.org, input.namespace, writer_actor(), shas
        )
    except Exception as e:  # noqa: BLE001 — a history read never blocks a capture
        degradations.partial("memory", "rejected_before_unchecked", e)
        return set()


async def captures_of(org: str, namespace: str, me: str) -> str:
    """Whose captures `mine` holds: '' (every capture in the namespace) where the
    namespace is the caller's own and the caller may keep any capture there, as the
    single user (rule (b)) or a person with ADMIN on it (rule (a), or (c) for its own);
    else `me`, the captures rule (c) lets it decide, so a service account's or a writer's
    count and list hold only rows its token can decide. A failed grant read raises."""
    from server.auth.authz import CachedGate
    from server.auth.single_user import single_user_person
    from server.identity.app.reviewers import person
    from server.operations.base import Role

    if not await own(org, namespace):
        return me
    if single_user_person():
        return ""
    auth = person()
    if auth is not None and await CachedGate(auth, org).admits(namespace, Role.ADMIN):
        return ""
    return me


async def rekey_held(
    state: WorkflowState, entries: list[_BulkSetEntry]
) -> tuple[list[_BulkSetEntry], dict[str, list[str]]]:
    """Move each entry whose key holds a fact, itself or at a sibling key of its base key,
    to its own sibling key (`sibling_key`), in the entries and in the extracted facts the
    evidence links are filed under, so the waiting row keeps its cited turns. Returns the
    entries and, for each sibling key, the ids of the rows that hold the key it was moved
    from or a sibling of it (`_family`).

    The siblings count because a kept sibling leaves the key it was captured over
    holding nothing, and the extractor, which never sees stored keys, names that key
    again when a later session changes the same rule: what that capture replaces is the
    kept sibling.

    One read covers the keys and their base keys' siblings. An entry whose own sibling
    key holds a fact is moved all the same, and the bulk write refuses it there
    (`review_required`) unless it folds into a stored row of its text. The pipeline's
    keys are unique within a batch, so each key has one sibling."""
    import server.memory.store as memory_repo

    siblings = {e.memory_key: sibling_key(e.memory_key, sha256_value(e.value)) for e in entries}
    held = await memory_repo.fact_ids_by_keys(
        state.org,
        state.namespace,
        sorted(siblings),
        bases=sorted({base_key(key) for key in siblings}),
    )
    families = {key: _family(key, held) for key in siblings}
    moves = {key: sib for key, sib in siblings.items() if families[key]}
    if not moves:
        return entries, {}
    for fact in state.extracted_facts:
        key = str(fact.get("key", "")).strip()
        if key in moves:
            fact["key"] = moves[key]
    moved = [
        e.model_copy(update={"memory_key": moves[e.memory_key]}) if e.memory_key in moves else e
        for e in entries
    ]
    return moved, {sib: families[key] for key, sib in moves.items()}


def _family(key: str, held: Mapping[str, list[str]]) -> list[str]:
    """The ids `held` (key -> the ids of the rows holding it) has at `key` or at a
    sibling key of its base key, in key order."""
    base = base_key(key)
    return [i for k in sorted(held) if k == key or is_sibling(k, base) for i in held[k]]


async def peer_heads(
    org: str,
    namespace: str,
    rows: list[Any],
    *,
    strong: bool = False,
    follow: bool = True,
    ch: Any = None,
) -> dict[str, MemoryRow]:
    """The current versions of the rows each of `rows` names in `conflict_with`, and, with
    `follow`, of the rows a retired one's `superseded_by` chain leads to, by memory id:
    what `split_peers` and `live_peers` read. One read of the named rows, then one more
    per link only while a row read is retired, at most `HOPS`. No row naming a peer
    issues no statement."""
    import server.memory.store as memory_repo

    want = {str(p) for r in rows for p in (row_field(r, "conflict_with") or []) if p}
    heads: dict[str, MemoryRow] = {}
    for _ in range(HOPS + 1 if follow else 1):
        if not want:
            break
        heads.update(
            await memory_repo.heads_by_ids(org, namespace, sorted(want), ch=ch, strong=strong)
        )
        want = {
            str(h.superseded_by)
            for h in heads.values()
            if h.status not in VALUE_STATUSES and h.superseded_by
        } - set(heads)
    return heads
