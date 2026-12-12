"""The reads that serve out-of-date memories (docs/architecture/memory-architecture.md,
"Memories made stale by an event"): `memory.get`'s `events`, `memory.health`'s
`staleness.event_*` and `namespace.validate`'s `event_stale`.

A memory is out of date when a PR or issue its current text calls unfinished merged or
closed after the text was written (`event_refs.marks`). The link worker keeps each
memory's refs in loom.memory_event_refs; a read joins them here to the PR-history
mirror's current rows of their items (`item_states_of`), so nothing about an item is
stored with the memory. Every read keeps only the refs of repositories the caller may
read, before any item is read.

`configured_repos()` raises `RegistryUnread` until the self-service registry has been read
since the process started. `events_of` reads it inside its own catch; `marked_memories`,
`event_staleness` and `event_stale_skip_cause` raise it, and their callers catch.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.code.app import memory_links as code
from server.code.app.event_coverage import event_coverage
from server.code.domain.event_coverage import NO_REPOSITORY, EventCoverage
from server.code.domain.index import remote
from server.code.domain.index.repos import (
    RegistryUnread,
    RepoConfig,
    configured_repos,
    derived_once,
    repo_members,
)
from server.memory.api.models_admin import EventStaleSample
from server.memory.app.code_link_reads import inputs_now, readable_namespaces
from server.memory.domain.event_refs import (
    CUE_CLASSES,
    EventFlag,
    EventRef,
    ItemState,
    closed_after_write,
    item_state,
    marks,
    phrase,
    to_event_ref,
    to_flag,
)
from server.memory.store import code_links as link_store
from server.memory.store import event_refs as store
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The cued refs one namespace read takes; a full read makes every count a lower bound.
_NAMESPACE_REFS = 10_000  # not a setting: memory.health's wire comment states this bound
# Memory heads read a statement while candidates are walked: a small `limit` reads one.
_MARKED_PAGE = 500  # not a setting: a page size; no answer depends on it
# The out-of-date memories `memory.health` counts, and those it lists.
_HEALTH_MARKED = 1000  # not a setting: memory.health's wire comment states this bound
_HEALTH_SAMPLES = 50
# The repositories whose coverage `memory.health` lists.
_COVERAGE_REPOS = 20


def _item_of(items: Mapping[tuple[str, str], ItemState], ref: Mapping[str, Any]) -> ItemState:
    """The state the mirror holds of `ref`'s item; unknown when it holds none."""
    return items.get((str(ref["code_namespace"]), str(ref["ref"])), ItemState.UNKNOWN)


async def item_states_of(
    org: str, refs: Sequence[Mapping[str, Any]]
) -> dict[tuple[str, str], ItemState]:
    """(code namespace, ref) -> the item's state as the mirror holds it now, for each
    number among `refs`: one read per repository, side by side. A number the mirror does
    not hold reads unknown, and so never marks."""
    numbers: dict[str, set[int]] = defaultdict(set)
    for r in refs:
        if str(r["ref"]).isdigit():
            numbers[str(r["code_namespace"])].add(int(r["ref"]))
    trunks = sorted(numbers)
    reads = await asyncio.gather(
        *(code.item_states(org, cns, sorted(numbers[cns])) for cns in trunks)
    )
    return {
        (cns, str(n)): item_state(rows.get(n, []))
        for cns, rows in zip(trunks, reads, strict=True)
        for n in numbers[cns]
    }


class Marked(NamedTuple):
    """One out-of-date memory: the ref that marks it, its head and the flag."""

    # The marking ref's row as `cued_in_namespace` reads it (`memory_id` as text).
    ref: dict[str, Any]
    # The memory's head as `heads_by_identity` reads it. Its id is `head["mid"]`; it has
    # no `memory_id` key.
    head: dict[str, Any]
    flag: EventFlag


def _event_at(ref: Mapping[str, Any], items: Mapping[tuple[str, str], ItemState]) -> datetime:
    at = _item_of(items, ref).event_at
    assert at is not None  # set on every item `closed_after_write` keeps
    return at


async def marked_memories(
    org: str,
    ns: str,
    *,
    cns: str = "",
    keys: Sequence[str] = (),
    limit: int = 1000,
    where: Callable[[Mapping[str, Any]], bool] | None = None,
) -> tuple[list[Marked], bool]:
    """Up to `limit` of the namespace's out-of-date memories (of the code namespace `cns`
    and the keys `keys` when given) whose head `where` keeps, newest event first, each
    with the newest event that marks it. Only repositories the caller may read count.
    The bool is True when more may exist: the refs read was full, or memories were left
    unread past `limit`. A failed read raises, `RegistryUnread` included."""
    refs = await store.cued_in_namespace(org, ns, cns=cns, keys=keys, limit=_NAMESPACE_REFS)
    more = len(refs) >= _NAMESPACE_REFS
    refs = [r for r in refs if r["cue"] in CUE_CLASSES]
    readable = await readable_namespaces(org, {str(r["code_namespace"]) for r in refs})
    refs = [r for r in refs if r["code_namespace"] in readable]
    items = await item_states_of(org, refs)

    # Each memory's refs whose item closed after its text was written, newest event
    # first, and the memories by their newest such event. The heads decide the rest.
    by_memory: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in refs:
        if closed_after_write(r, _item_of(items, r)):
            by_memory[str(r["memory_id"])].append(r)
    candidates = [
        sorted(rs, key=lambda r: _event_at(r, items), reverse=True) for rs in by_memory.values()
    ]
    candidates.sort(key=lambda rs: _event_at(rs[0], items), reverse=True)

    kept: list[Marked] = []
    for start in range(0, len(candidates), _MARKED_PAGE):
        page = candidates[start : start + _MARKED_PAGE]
        heads = await link_store.heads_by_identity(org, [_memory_of(rs[0]) for rs in page])
        head_by_id = {str(h["mid"]): h for h in heads}
        with derived_once():  # each head is asked for its trunk
            # `walked`: the candidates read so far, this one included
            for walked, rs in enumerate(page, start + 1):
                head = head_by_id.get(str(rs[0]["memory_id"]))
                if head is None or (where is not None and not where(head)):
                    continue
                now = inputs_now(org, head)
                ref = next((r for r in rs if marks(r, _item_of(items, r), head, now)), None)
                if ref is None:
                    continue
                kept.append(Marked(ref, head, to_flag(ref, _item_of(items, ref))))
                if len(kept) >= limit:
                    return kept, more or walked < len(candidates)
    return kept, more


def _memory_of(ref: Mapping[str, Any]) -> link_store.LinkedMemory:
    """The memory a ref belongs to, as `heads_by_identity` reads it."""
    return (
        str(ref["namespace"]),
        str(ref["agent"]),
        str(ref["user_id"]),
        str(ref["session_id"]),
        str(ref["memory_key"]),
        str(ref["memory_id"]),
    )


def sample_of(m: Marked) -> EventStaleSample:
    """An out-of-date memory as `memory.health` and `namespace.validate` list it."""
    return EventStaleSample(
        memory_key=str(m.head["memory_key"]),
        memory_id=str(m.head["mid"]),
        ref=m.flag.ref,
        kind=m.flag.kind,
        state=m.flag.state,
        state_reason=m.flag.state_reason,
        event_at=m.flag.at,
        cue=m.flag.cue,
        by=str(m.head["actor"] or ""),
        phrase=phrase(m.flag),
    )


async def events_of(org: str, head: dict[str, Any]) -> list[EventRef]:
    """The PRs and issues `head` (a memory.get row in `code_link_reads.head_of`'s shape)
    names as it is now, in repositories the caller may read, each with its item's state
    and whether it makes the memory out of date; [] when they cannot be read."""
    try:
        if not code.code_namespaces():
            return []  # no repository is indexed: no ref can name one
        refs = await store.refs_for_memories(org, [(str(head["namespace"]), str(head["mid"]))])
        with derived_once():
            now = inputs_now(org, head)
        refs = [
            r
            for r in refs
            if r["inputs_hash"] == now and not str(r["code_namespace"]).startswith("repo:")
        ]
        readable = await readable_namespaces(org, {str(r["code_namespace"]) for r in refs})
        refs = [r for r in refs if r["code_namespace"] in readable]
        items = await item_states_of(org, refs)
    except Exception as e:  # noqa: BLE001 — the events are additive to the read
        degradations.partial("memory.get", "events_dropped", e)
        log.debug("event refs unavailable: %s", e)
        return []
    # by repository, then numbers in numeric order (refs hold no leading zeros)
    refs.sort(key=lambda r: (str(r["code_namespace"]), len(str(r["ref"])), str(r["ref"])))
    events = []
    for r in refs:
        item = _item_of(items, r)
        events.append(to_event_ref(r, item, marked=marks(r, item, head, now)))
    return events


# --- memory.health and namespace.validate ------------------------------------------------


def _org_indexes_any(org: str) -> bool:
    """Whether the org indexes any repository; True while the registry is unread, so a
    registry not read yet never reads as "no repository"."""
    try:
        return any(cfg.org == org for cfg in configured_repos())
    except RegistryUnread:
        return True


def _trunk_entries(org: str) -> dict[str, RepoConfig]:
    """`repo:` tag -> the trunk entry of the org's repository it names, for the tag of
    every entry's remote (a fork's too), in one pass over the entries."""
    members: dict[str, list[RepoConfig]] = defaultdict(list)
    for cfg in configured_repos():
        if cfg.org == org:
            members[cfg.repo].append(cfg)
    entries: dict[str, RepoConfig] = {}
    for repo, group in members.items():
        trunk = repo_members(org, repo, group)[0]
        for cfg in group:
            entries.setdefault(_tag_of(cfg), trunk)
    return entries


def _tag_of(cfg: RepoConfig) -> str:
    """The `repo:` tag of the entry's own remote."""
    return remote.repo_tag(cfg.git_remote or cfg.repo)


async def _coverage_tags(
    org: str, ns: str, *, repo_tag: str = ""
) -> list[tuple[str, RepoConfig | None]]:
    """The repositories whose coverage the caller may see for this namespace, as (`repo:`
    tag, trunk entry or None), at most 20: `repo_tag` (the request's X-Loom-Repo) first,
    then those the namespace's refs name. An entry whose trunk the caller may not read is
    left out, since its coverage names the repository and its forge host; a repository
    not indexed here is kept, its tag being all that is shown. `repo_tag` is always kept:
    the header is the client's, so an entry the caller may not read answers as a
    repository no entry names (None), which shows only the tag."""
    entries = _trunk_entries(org)  # first: an unread registry raises before any read
    named = await store.code_namespaces_of(org, ns, limit=_COVERAGE_REPOS)
    tag_of_trunk = {cfg.namespace: _tag_of(cfg) for cfg in entries.values()}
    tags = [repo_tag] if repo_tag else []
    for cns in named:
        tag = cns if cns.startswith("repo:") else tag_of_trunk.get(cns, "")
        if tag and tag not in tags:
            tags.append(tag)  # a trunk no entry indexes any more has no tag: left out
    readable = await readable_namespaces(org, {entries[t].namespace for t in tags if t in entries})
    pairs: list[tuple[str, RepoConfig | None]] = []
    for tag in tags:
        cfg = entries.get(tag)
        if cfg is not None and cfg.namespace not in readable:
            if tag != repo_tag:
                continue
            cfg = None
        pairs.append((tag, cfg))
    return pairs[:_COVERAGE_REPOS]


class EventStaleness(NamedTuple):
    """`memory.health`'s `staleness.event_*` fields, named as the wire names them."""

    event_flagged: int
    event_flagged_lower_bound: bool
    event_flagged_rows: list[EventStaleSample]
    event_coverage: list[EventCoverage]


async def event_staleness(org: str, ns: str, *, repo_tag: str = "") -> EventStaleness:
    """The namespace's out-of-date memories and the coverage of the repositories they
    name, for `memory.health`; `repo_tag` (the request's X-Loom-Repo) is listed first. In
    an org that indexes no repository nothing is read: no ref can mark there. A failed
    read raises, `RegistryUnread` included."""
    if not _org_indexes_any(org):
        # no entry of the org exists to gate: the header's repository is one not indexed
        if repo_tag:
            cov = await event_coverage(org, repo_tag, cfg=None)
        else:
            cov = NO_REPOSITORY.model_copy()
        return EventStaleness(
            event_flagged=0,
            event_flagged_lower_bound=False,
            event_flagged_rows=[],
            event_coverage=[cov],
        )
    (marked, more), tags = await asyncio.gather(
        marked_memories(org, ns, limit=_HEALTH_MARKED),
        _coverage_tags(org, ns, repo_tag=repo_tag),
    )
    coverage = await asyncio.gather(*(event_coverage(org, tag, cfg=cfg) for tag, cfg in tags))
    return EventStaleness(
        event_flagged=len(marked),
        event_flagged_lower_bound=more,
        event_flagged_rows=[sample_of(m) for m in marked[:_HEALTH_SAMPLES]],
        event_coverage=list(coverage),
    )


async def event_stale_skip_cause(org: str, ns: str) -> str:
    """Why `namespace.validate` skips `event_stale` here, as a coverage cause; '' when it
    runs. `repo_not_indexed` when the org indexes no repository; the first cause when
    the coverage of every repository the namespace's refs name that the caller may read
    is off; with no such repository, PR history or the link worker off, since without
    them no ref can mark or none is written. A failed read raises, `RegistryUnread`
    included."""
    if not _org_indexes_any(org):
        return "repo_not_indexed"
    tags = await _coverage_tags(org, ns)
    coverage = await asyncio.gather(*(event_coverage(org, tag, cfg=cfg) for tag, cfg in tags))
    if coverage:
        return coverage[0].cause if all(c.state == "off" for c in coverage) else ""
    if not settings.code_pr_history_enabled:
        return "pr_history_off"
    if not settings.memory_code_links_enabled:
        return "link_worker_off"
    return ""
