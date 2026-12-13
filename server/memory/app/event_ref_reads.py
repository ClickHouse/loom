"""The reads that serve out-of-date memories (docs/architecture/memory-architecture.md,
"Memories made stale by an event"): the event flag every memory read serves on an
out-of-date revision (`guidance_event_flags`), `memory.get`'s `events`,
`memory.health`'s `staleness.event_*` and `namespace.validate`'s `event_stale`.

A memory is out of date when a PR or issue its current text calls unfinished merged or
closed after the text was written, or a PR from a branch it calls unfinished merged then
(`event_refs.marks`). The link worker keeps each memory's refs in loom.memory_event_refs;
a read joins them here to the PR-history mirror's current rows of their items
(`item_states_of`), so nothing about an item is stored with the memory. Every read keeps
only the refs of repositories the caller may read, before any item is read.

`configured_repos()` raises `RegistryUnread` until the self-service registry has been read
since the process started. `guidance_event_flags` reads it through `guidance_candidates`,
which leaves such a row out, and `events_of` inside its own catch; `marked_memories`,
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
)
from server.memory.api.models_admin import EventStaleSample
from server.memory.app.code_link_reads import (
    code_namespace_for,
    guidance_candidates,
    inputs_now,
    memory_inputs,
    readable_namespaces,
)
from server.memory.app.provenance import others_writer
from server.memory.domain.event_refs import (
    CUE_CLASSES,
    EventFlag,
    EventRef,
    ItemState,
    branch_state,
    closed_after_write,
    item_state,
    marks,
    phrase,
    to_event_ref,
    to_flag,
)
from server.memory.domain.fact_scope import ascii_lower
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
# The seconds the event flags of one read may take, the bound a search puts on its other
# guidance reads (`dispute_mark.MARK_TIMEOUT_S`); a late read leaves every row unflagged.
FLAGS_TIMEOUT_S = 0.2  # not a setting: a search's latency budget, as MARK_TIMEOUT_S


def _item_of(items: Mapping[tuple[str, str], ItemState], ref: Mapping[str, Any]) -> ItemState:
    """The state the mirror holds of `ref`'s item; unknown when it holds none."""
    return items.get((str(ref["code_namespace"]), str(ref["ref"])), ItemState.UNKNOWN)


async def item_states_of(
    org: str, refs: Sequence[Mapping[str, Any]]
) -> dict[tuple[str, str], ItemState]:
    """(code namespace, ref) -> the item's state as the mirror holds it now, for each ref
    among `refs`: a number's PR or issue, or the newest merged PR opened from a branch
    (named in any case). One read per repository for numbers and one for branches, all
    side by side. A ref the mirror does not hold reads unknown, and so never marks. A
    failed number read raises; a failed branch read leaves only the branches unknown
    (`_branch_states`)."""
    numbers: dict[str, set[int]] = defaultdict(set)
    branches: dict[str, set[str]] = defaultdict(set)
    for r in refs:
        cns, ref = str(r["code_namespace"]), str(r["ref"])
        if ref.isdigit():
            numbers[cns].add(int(ref))
        else:
            branches[cns].add(ref)
    number_trunks, branch_trunks = sorted(numbers), sorted(branches)
    number_reads, branch_reads = await asyncio.gather(
        asyncio.gather(
            *(code.item_states(org, cns, sorted(numbers[cns])) for cns in number_trunks)
        ),
        asyncio.gather(
            *(
                _branch_states(org, cns, sorted({ascii_lower(b) for b in branches[cns]}))
                for cns in branch_trunks
            )
        ),
    )
    states = {
        (cns, str(n)): item_state(rows.get(n, []))
        for cns, rows in zip(number_trunks, number_reads, strict=True)
        for n in numbers[cns]
    }
    for cns, merged in zip(branch_trunks, branch_reads, strict=True):
        for name in branches[cns]:
            if (row := merged.get(ascii_lower(name))) is not None:
                states[(cns, name)] = branch_state(row)
    return states


async def _branch_states(org: str, cns: str, names: list[str]) -> dict[str, dict[str, Any]]:
    """`code.branch_states`, or {} when it fails: branch refs then read unknown, and the
    number refs read beside them keep their states."""
    try:
        return await code.branch_states(org, cns, names)
    except Exception as e:  # noqa: BLE001 — a failed branch read must not take the number refs' marks with it
        degradations.partial("event_refs", "branch_state_unknown", e)
        log.debug("branch states unavailable: %s", type(e).__name__)
        return {}


async def guidance_event_flags(
    org: str, rows: Sequence[Mapping[str, Any]], *, timeout_s: float = FLAGS_TIMEOUT_S
) -> list[EventFlag | None]:
    """The event flag of each row (a revision a read serves), aligned with `rows`: set
    when a PR or issue its text calls unfinished merged or closed after it was written,
    or a PR from a branch it calls unfinished merged then, else None. All None when the
    refs or the items cannot be read within `timeout_s`, so an unreadable event leaves
    every read as it was. A row carries what `guidance_candidates` and `event_refs.marks`
    read (`memory_id`, `namespace`, `tags`, `files`, `user_id`, `content_sha256`,
    `status` and the attestation columns) and its `actor`, which the flag names when the
    caller did not write it (`others_writer`).
    Nothing is read when no row is in a repository indexed here, which includes every row
    while the registry is unread (`guidance_candidates`)."""
    try:
        async with asyncio.timeout(timeout_s):
            flags = await _event_flags(org, rows)
    except Exception as e:  # noqa: BLE001 — an unreadable event leaves guidance unchanged
        degradations.partial("use_guidance", "event_state_unknown", e)
        log.debug("event flags unavailable: %s", type(e).__name__)
        return [None] * len(rows)
    return [flags.get(i) for i in range(len(rows))]


async def _event_flags(org: str, rows: Sequence[Mapping[str, Any]]) -> dict[int, EventFlag]:
    """The flags `guidance_event_flags` serves, by row index; a row that is not out of
    date has none. Only refs of the rows' current text, in repositories the caller may
    read, are asked of the mirror."""
    candidates = guidance_candidates(org, rows, ["unknown"] * len(rows))
    if not candidates:
        return {}
    inputs_of = {mid: inputs for mid, _, _, inputs in candidates.values()}
    memories = sorted({(ns, mid) for mid, ns, _, _ in candidates.values()})
    refs = [
        r
        for r in await store.cued_for_memories(org, memories)
        if r["cue"] in CUE_CLASSES and r["inputs_hash"] == inputs_of.get(r["memory_id"])
    ]
    if not refs:
        return {}
    readable = await readable_namespaces(org, {str(r["code_namespace"]) for r in refs})
    refs = [r for r in refs if r["code_namespace"] in readable]
    items = await item_states_of(org, refs)
    refs_of: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in refs:
        refs_of[r["memory_id"]].append(r)
    flags: dict[int, EventFlag] = {}
    for i, (mid, _, _, inputs) in candidates.items():
        marking = [r for r in refs_of[mid] if marks(r, _item_of(items, r), rows[i], inputs)]
        if marking:
            ref = max(marking, key=lambda r: _event_at(r, items))  # the newest event
            writer = others_writer(str(rows[i].get("actor") or ""))
            flags[i] = to_flag(ref, _item_of(items, ref), writer=writer)
    return flags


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
    """The PRs, issues and branches `head` (a memory.get row in `code_link_reads.head_of`'s
    shape) names as it is now, in repositories the caller may read, each with its item's
    state and whether it makes the memory out of date; [] when they cannot be read."""
    try:
        if not code.code_namespaces():
            return []  # no repository is indexed: no ref can name one
        tags = [str(t) for t in head.get("tags") or []]
        with derived_once():
            cns = code_namespace_for(org, str(head["namespace"]), tags)
        if not cns:
            return []  # only tag rows can exist, and they are not served
        refs = await store.refs_for_memories(org, [(str(head["namespace"]), str(head["mid"]))])
        now = memory_inputs(head, cns)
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
    refs.sort(key=_event_order)
    events = []
    for r in refs:
        item = _item_of(items, r)
        events.append(to_event_ref(r, item, marked=marks(r, item, head, now)))
    return events


def _event_order(ref: Mapping[str, Any]) -> tuple[str, int, str]:
    """memory.get's order of a memory's refs: by repository, numbers first in numeric
    order (refs hold no leading zeros and at most 7 digits), then branches by name."""
    cns, name = str(ref["code_namespace"]), str(ref["ref"])
    return (cns, 0, name.zfill(7)) if name.isdigit() else (cns, 1, name)


# --- memory.health and namespace.validate ------------------------------------------------


def _org_indexes_any(org: str) -> bool:
    """Whether the org indexes any repository; True while the registry is unread, so a
    registry not read yet never reads as "no repository"."""
    try:
        return any(cfg.org == org for cfg in configured_repos())
    except RegistryUnread:
        return True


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
    entries = code.trunk_entries(org)  # first: an unread registry raises before any read
    named = await store.code_namespaces_of(org, ns, limit=_COVERAGE_REPOS)
    tag_of_trunk = {
        cfg.namespace: remote.repo_tag(cfg.git_remote or cfg.repo) for cfg in entries.values()
    }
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
