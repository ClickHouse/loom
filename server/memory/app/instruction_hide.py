"""Leaving out of a served answer the memories a repository's instruction file already
carries, through a per-replica cache of the refs that decide it; and the per-replica
answer of whether an org holds any ref, which memory reads ask.

A request names its repository with `X-Loom-Repo` and its client with `X-Loom-Client`
(`server.memory.domain.request_repo`). A memory is hidden from it while a `present` or
`kept` ref of that repository holds the memory at its current hash, in a file the
request's client loads (the ref's `loaded_by`). A ref names its key under its namespace:
it stays under the name the key was synced in, and a write moves the key between the
namespace and its derived shadow, so it hides the key's row under either name. A request
with no `X-Loom-Client` hides only what both clients load; a request with no `X-Loom-Repo`
hides nothing. A failed read of the refs serves every memory, and so does a namespace that
holds more refs than one read keeps. Hiding is a serving decision: no memory is written.

The refs are read for the namespaces the served rows sit in, each with its derived shadow,
so a ref of a namespace the request does not serve from never changes what it hides. One
cached read per (org, repository, namespace) serves both clients. It selects the refs of
rows the request's labels or read scope hide too, so it runs uncounted in the request
(`present_refs`). A sync calls `forget` for its org, so this replica serves what it just
wrote; another replica catches up within the TTL. `org_has_refs_cached` answers whether an
org holds any ref, so a memory read in an org that never synced reads no ref.
"""

from __future__ import annotations

from collections import ChainMap
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from server.core.ch import uncounted_in_request
from server.core.hashing import hash_text
from server.core.naming import every_key_name, key_names, target_of
from server.core.ttl_cache import TtlCache
from server.memory.domain.request_repo import current_request_client, current_request_repo
from server.memory.domain.trust import hash_is_set, row_content_sha256
from server.memory.store import instructions as store
from server.observability import degradations
from server.observability.metrics import record_memory_drop

# A memory as the hide matches a served hit: the namespace a row of its key is stored
# under or its derived shadow's, by the target (`naming.target_of`), agent, user, session,
# key and the hash prefix its marker carries.
StatedKey = tuple[str, str, str, str, str, str]


@dataclass(frozen=True, slots=True)
class _TargetRefs:
    """The present and kept refs of a repository under one namespace and its derived
    shadow, each with the bits of the clients that load its file, and whether either name
    holds more refs than one read keeps (`store.REFS_PER_NAMESPACE`). A namespace past it
    holds no refs here: which of its refs one read keeps depends on refs of rows the
    request may not read, so it hides nothing."""

    masks: dict[StatedKey, int]
    over: bool


# (org, repo_id, namespace) → the repository's refs of the namespace (`_TargetRefs`).
_PRESENT: TtlCache[tuple[str, str, str], _TargetRefs] = TtlCache(
    60.0,
    name="memory.instruction_refs_present",
    maxsize=4096,
    weigh=lambda entry: len(entry.masks),
    maxweight=500_000,
)
# org → whether it holds any ref.
_ORG: TtlCache[str, bool] = TtlCache(60.0, name="memory.instruction_refs_org", maxsize=4096)

# The per-request work counter of the memories left out.
WORK_KEY = "in_instruction_file_dropped"
# The `loom.memory.drops` stage of a memory left out here: a drop stage, not an LLM stage.
DROP_STAGE = "instruction_file"

# One bit per client that can load an instruction file.
CLIENT_BIT = {"claude-code": 1, "codex": 2}
# The bits a request with no `X-Loom-Client` needs: a ref hides only what both load.
BOTH = 3


def client_mask(loaded_by: Iterable[str]) -> int:
    """The bits of the clients in `loaded_by`; 0 for none."""
    return sum(CLIENT_BIT.get(client, 0) for client in set(loaded_by))


@dataclass(frozen=True, slots=True)
class Stated:
    """The memories a request's repository already states, and what the request needs."""

    # key → the bits of the clients that load a file holding the memory at that hash
    masks: Mapping[StatedKey, int]
    # the bit of the request's client, or BOTH when the request named none
    need: int

    def holds(self, key: StatedKey | None) -> bool:
        """Whether a file the request's client loads holds the memory at this hash."""
        return key is not None and (self.masks.get(key, 0) & self.need) == self.need


# What a request hides when it names no repository, or nothing can be read.
NOTHING = Stated({}, BOTH)


async def org_has_refs_cached(org: str) -> bool:
    """Whether the org holds any ref, cached 60 s per replica (raises on a failed read)."""
    has = _ORG.get(org)
    if has is None:
        has = await store.org_has_refs(org)
        _ORG.put(org, has)
    return has


async def _present_masks(org: str, repo_id: str, targets: Iterable[str]) -> dict[str, _TargetRefs]:
    """The repository's refs of each of `targets` (`_TargetRefs`), cached 60 s per replica;
    the ones not cached are read in one statement, under each target's names
    (`naming.key_names`). A watermark row, a declined row and a row no client loads hide
    nothing, so they are left out, and so is every ref of a target past the read's cap. A
    sync's `forget` while the read runs keeps what it read out of the cache: it may
    predate the sync's write."""
    out: dict[str, _TargetRefs] = {}
    missing: list[str] = []
    for target in sorted(set(targets)):
        cached = _PRESENT.get((org, repo_id, target))
        if cached is None:
            missing.append(target)
        else:
            out[target] = cached
    if not missing:
        return out
    generation = _PRESENT.generation
    read = await store.refs_for_repo(org, repo_id, every_key_name(missing))
    masks: dict[str, dict[StatedKey, int]] = {target: {} for target in missing}
    for ref in read.refs.values():
        bits = client_mask(ref.loaded_by)
        if ref.state in ("present", "kept") and bits:
            key = (
                target_of(ref.namespace),
                ref.agent,
                ref.user_id,
                ref.session_id,
                ref.memory_key,
                ref.content_sha8,
            )
            of_target = masks[key[0]]
            of_target[key] = of_target.get(key, 0) | bits
    for target in missing:
        over = not read.over.isdisjoint(key_names(target))
        entry = _TargetRefs({} if over else masks[target], over)
        _PRESENT.put((org, repo_id, target), entry, generation=generation)
        out[target] = entry
    return out


async def present_refs(org: str, targets: Iterable[str], *, op: str) -> Stated:
    """What the request's repository already states for the request's client, in each of
    `targets` (the namespaces the served rows sit in, by their target), which is iterated
    only when the request names its repository. NOTHING without `X-Loom-Repo` or a target,
    and when the read fails (noted as a partial answer: the memory is served). A namespace
    whose refs pass the read's cap hides nothing, noted as a partial answer
    (`instruction_refs_over_cap`). The read selects the refs of rows the request's labels
    or read scope hide too, so it runs uncounted in the request (`ch.uncounted_in_request`):
    in no statement total, `Server-Timing` or ledger row, with the op alone in its
    `log_comment`, and what it logs is logged once it ends. No probe of whether the org
    holds a ref gates it: whether it runs, and so whether it can fail, would depend on refs
    of namespaces the caller does not read."""
    repo_id = current_request_repo()
    if not repo_id:
        return NOTHING
    wanted = set(targets)
    if not wanted:
        return NOTHING
    try:
        with uncounted_in_request():
            read = await _present_masks(org, repo_id, wanted)
    except Exception as e:  # noqa: BLE001 — a failed read serves the memory, never hides it
        degradations.partial(op, "instruction_refs_unread", e)
        return NOTHING
    if over := sorted(target for target, entry in read.items() if entry.over):
        cap = store.REFS_PER_NAMESPACE
        # The served rows sit in these namespaces, so the note tells the caller nothing new.
        degradations.partial(
            op, "instruction_refs_over_cap", f"more than {cap:,} in {', '.join(over)}"
        )
    held = [entry.masks for entry in read.values() if entry.masks]
    return Stated(ChainMap(*held), CLIENT_BIT.get(current_request_client(), BOTH))


def stated_key(home_ns: str, hit: Any) -> StatedKey | None:
    """The memory a served hit shows and the hash prefix of the text it shows. A search
    hit carries `_row_identity` and `_row_content_sha256`; a listed row (startup recall,
    pins) carries `row`. None when the hit's leg read no identity or no hash: such a hit
    is always served."""
    who = getattr(hit, "_row_identity", None)
    row = getattr(hit, "row", None)
    if who is None and row is not None:
        who = (row.agent, row.user_id, row.session_id)
    sha = hash_text(getattr(hit, "_row_content_sha256", "")) or (
        row_content_sha256(row) if row is not None else ""
    )
    if who is None or not hash_is_set(sha):
        return None
    # A hit of the request's own namespace may leave `namespace` empty.
    namespace = getattr(hit, "namespace", "") or (row.namespace if row is not None else "")
    agent, user_id, session_id = who
    return (
        target_of(namespace or home_ns),
        agent,
        user_id,
        session_id,
        str(hit.memory_key),
        sha[:8],
    )


async def drop_stated(org: str, home_ns: str, hits: list[Any], *, op: str, surface: str) -> int:
    """Remove from `hits`, in place, the memories the request's repository already states
    for its client; how many memories were removed, a memory listed twice (pinned and
    recent) counted once. `surface` names the serving path in the drops metric."""
    if not hits or not current_request_repo():
        return 0
    keys = [stated_key(home_ns, hit) for hit in hits]
    refs = await present_refs(org, {key[0] for key in keys if key is not None}, op=op)
    if not refs.masks:
        return 0
    served: list[Any] = []
    stated: set[StatedKey] = set()
    for hit, key in zip(hits, keys, strict=True):
        if key is not None and refs.holds(key):
            stated.add(key)
        else:
            served.append(hit)
    if stated:
        hits[:] = served
        record_memory_drop(stage=DROP_STAGE, reason=surface, n=len(stated))
    return len(stated)


def count_stated(work: dict[str, Any], dropped: int) -> None:
    """Add `dropped` to the request's `in_instruction_file_dropped` work counter, which
    is left out while nothing was dropped."""
    if dropped:
        work[WORK_KEY] = int(work.get(WORK_KEY) or 0) + dropped


def _row_stated_key(row: Mapping[str, Any]) -> StatedKey | None:
    """`stated_key` for a memory.for_file row; None when it holds no hash."""
    sha = hash_text(row.get("content_sha256"))
    if not hash_is_set(sha):
        return None
    return (
        target_of(str(row["namespace"])),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
        sha[:8],
    )


def row_targets(rows: Iterable[Mapping[str, Any]]) -> Iterator[str]:
    """The namespaces, by their target, of the memory.for_file rows the hide can match: the
    `targets` of `present_refs` for them, read only when it reads refs."""
    return (key[0] for row in rows if (key := _row_stated_key(row)) is not None)


def drop_stated_rows(rows: list[dict[str, Any]], refs: Stated) -> tuple[list[dict[str, Any]], int]:
    """memory.for_file's rows without the ones `refs` holds, and how many were left out."""
    if not refs.masks or not rows:
        return rows, 0
    served = [row for row in rows if not refs.holds(_row_stated_key(row))]
    dropped = len(rows) - len(served)
    if dropped:
        record_memory_drop(stage=DROP_STAGE, reason="for_file", n=dropped)
    return served, dropped


def note_org_has_refs(org: str) -> None:
    """A read found a ref of `org`: this replica's answer of whether it holds any says so."""
    _ORG.put(org, True)


def forget(org: str) -> None:
    """After a sync wrote refs for `org`: drop this replica's cached refs of the org."""
    _PRESENT.pop_where(lambda key, _value: key[0] == org)
    note_org_has_refs(org)
