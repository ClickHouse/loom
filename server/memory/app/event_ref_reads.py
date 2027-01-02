"""The reads that serve out-of-date memories (docs/architecture/memory-architecture.md,
"Memories made stale by an event"): the event flag every memory read serves on an
out-of-date revision (`guidance_event_flags`), `memory.get`'s `events`,
`memory.health`'s `staleness.event_*`, `namespace.validate`'s `event_stale` and the slot a
session-start context.pack carries (`out_of_date_slot`).

The reads that list a namespace's out-of-date memories (`marked_memories`, and the slot's
gap check) and the repositories its refs name (`_coverage_tags`) stay inside the request's
read scope: under a request narrowed to one user or session, the refs and the heads are
that user's, or that session's. They count no ref of a memory the request's labels hide
(`event_refs.cued_in_namespace`), so the gap line, the coverage listed and the bound on
the refs read never depend on a memory the caller cannot read.

A memory is out of date when a PR or issue its current text calls unfinished merged or
closed after the text was written, or a PR from a branch it calls unfinished merged then
(`event_refs.marks`). The link worker keeps each memory's refs in loom.memory_event_refs;
a read joins them here to the PR-history mirror's current rows of their items
(`item_states_of`), so nothing about an item is stored with the memory. Every read keeps
only the refs of repositories the caller may read, before any item is read; a read of a
namespace's refs binds those repositories in its statement, so a ref into another one
takes no place under its bound. A request reads which repositories the refs of its
namespaces name, then checks the caller's reach on those once for all of its reads
(`trunk_reach`).

`configured_repos()` raises `RegistryUnread` until the self-service registry has been read
since the process started. `guidance_event_flags` reads it through `guidance_candidates`,
which leaves such a row out, and `events_of` and `out_of_date_slot` inside their own catch;
`trunk_reach` (before any read), `marked_memories` and `event_staleness` raise it, and
their callers catch.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.code.app import memory_links as code
from server.code.app.event_coverage import event_coverage
from server.code.domain.event_coverage import NO_REPOSITORY, EventCoverage, OutOfDateGap, gap_of
from server.code.domain.index import remote
from server.code.domain.index.repos import (
    RegistryUnread,
    RepoConfig,
    configured_repos,
    derived_once,
)
from server.core.ascii_case import ascii_lower
from server.identity.app.request_scope import request_narrowed, request_scope
from server.memory.api.models_admin import EventStaleSample
from server.memory.api.models_context import OutOfDateItem, OutOfDateSlot
from server.memory.app.code_link_pass import text_of
from server.memory.app.code_link_reads import (
    code_namespace_for,
    guidance_candidates,
    inputs_now,
    memory_inputs,
    readable_namespaces,
    readable_trunks,
)
from server.memory.app.provenance import others_writer, writer_actor
from server.memory.domain import memory_stage, record_kinds
from server.memory.domain.event_refs import (
    CUE_CLASSES,
    EventFlag,
    EventRef,
    ItemState,
    branch_state,
    closed_after_write,
    instruction,
    item_state,
    marks,
    phrase,
    slot_line,
    to_event_ref,
    to_flag,
)
from server.memory.domain.request_repo import current_request_client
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
    # By the memory's name and id and the inputs hash of the revision read, as
    # `guidance_code_states` reads links: the rows a guidance read serves need not carry
    # their writer, and the refs two stored rows of one id under one name made from the
    # same inputs say the same of the same items.
    inputs_of: dict[tuple[str, str], set[str]] = defaultdict(set)
    for mid, ns, _, inputs in candidates.values():
        inputs_of[ns, mid].add(inputs)
    refs = [
        r
        for r in await store.cued_for_memories(org, sorted(inputs_of))
        if r["cue"] in CUE_CLASSES and r["inputs_hash"] in inputs_of.get(_named(r), ())
    ]
    if not refs:
        return {}
    readable = await readable_namespaces(org, {str(r["code_namespace"]) for r in refs})
    refs = [r for r in refs if r["code_namespace"] in readable]
    items = await item_states_of(org, refs)
    refs_of: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in refs:
        refs_of[*_named(r), str(r["inputs_hash"])].append(r)
    flags: dict[int, EventFlag] = {}
    for i, (mid, ns, _, inputs) in candidates.items():
        mine = refs_of.get((ns, mid, inputs), [])
        marking = [r for r in mine if marks(r, _item_of(items, r), rows[i], inputs)]
        if marking:
            ref = max(marking, key=lambda r: _event_at(r, items))  # the newest event
            writer = others_writer(str(rows[i].get("actor") or ""))
            flags[i] = to_flag(ref, _item_of(items, ref), writer=writer)
    return flags


class TrunkReach(NamedTuple):
    """The repositories a request's reads of namespaces' event refs may touch, and those
    the caller may read among them, checked once for all of the reads (`trunk_reach`)."""

    # Trunk namespace -> trunk entry of every repository of the org
    # (`memory_links.org_repositories`): every code namespace a ref that can mark is in.
    trunks: dict[str, RepoConfig]
    # `repo:` tag -> trunk entry, for the tag of every entry.
    tags: dict[str, RepoConfig]
    # Namespace -> the code namespaces its refs name (`event_refs.repositories_named`).
    named: dict[str, list[str]]
    # The trunks the caller may read, of those the refs name and the header's.
    readable: frozenset[str]


def _trunk_of(trunks: Mapping[str, RepoConfig], tags: Mapping[str, RepoConfig], name: str) -> str:
    """The trunk a ref's code namespace `name` is of: itself, or that of the repository
    its indexed `repo:` tag names; '' for the tag of a repository not indexed here."""
    if name in trunks:
        return name
    cfg = tags.get(name)
    return cfg.namespace if cfg is not None else ""


async def trunk_reach(org: str, namespaces: Sequence[str], *, repo_tag: str = "") -> TrunkReach:
    """The org's repositories, the code namespaces the refs of each of `namespaces` name
    inside the request's read scope where its labels do not hide the memory (one read a
    namespace), and the trunks the caller may read among those the refs name, directly or
    through an indexed `repo:` tag, and that of the entry `repo_tag` (the request's
    X-Loom-Repo) names: each checked once, through one gate (`readable_trunks`). A trunk
    no ref names is not checked, so it is neither noted unverified nor recorded as
    reached. An org with no repository reads nothing. Raises `RegistryUnread` while the
    registry is unread, before any read."""
    repos = code.org_repositories(org)
    if not repos.trunks:
        return TrunkReach({}, {}, {}, frozenset())
    scope = request_scope()
    indexed = sorted(tag for tag in repos.tags if tag)
    trunks = list(repos.trunks)
    names = await asyncio.gather(
        *(
            store.repositories_named(
                org, ns, scope=scope, trunks=trunks, tags=indexed, others=_COVERAGE_REPOS
            )
            for ns in namespaces
        )
    )
    wanted = {_trunk_of(repos.trunks, repos.tags, n) for found in names for n in found}
    if repo_tag and (header := repos.tags.get(repo_tag)) is not None:
        wanted.add(header.namespace)
    wanted.discard("")
    readable = await readable_trunks(org, wanted) if wanted else set()
    named = dict(zip(namespaces, names, strict=True))
    return TrunkReach(repos.trunks, repos.tags, named, frozenset(readable))


def _named(ref: Mapping[str, Any]) -> tuple[str, str]:
    """The namespace and memory id of `ref`."""
    return str(ref["namespace"]), str(ref["memory_id"])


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
    readable: Collection[str],
    keys: Sequence[str] = (),
    limit: int = 1000,
    where: Callable[[Mapping[str, Any]], bool] | None = None,
) -> tuple[list[Marked], bool]:
    """Up to `limit` of the namespace's out-of-date memories inside the request's read
    scope (of the keys `keys` when given) whose head `where` keeps, newest event first,
    each with the newest event that marks it. Only refs into the trunks `readable` count
    (those the caller may read, `trunk_reach`, or the one trunk a caller checked), and
    only refs of memories the request's labels do not hide: the refs read leaves out the
    others before its bound. The bool is True when more may exist: the refs read was
    full, or memories were left unread past `limit`. A failed read raises, `RegistryUnread`
    included, and so does a read scope that does not resolve, before any ref or memory is
    read."""
    scope = request_scope()
    refs = await store.cued_in_namespace(
        org, ns, scope=scope, readable=list(readable), keys=keys, limit=_NAMESPACE_REFS
    )
    more = len(refs) >= _NAMESPACE_REFS
    refs = [r for r in refs if r["cue"] in CUE_CLASSES]
    items = await item_states_of(org, refs)

    # Each memory's refs whose item closed after its text was written, newest event
    # first, and the memories by their newest such event. The heads decide the rest.
    by_memory = link_store.by_stored(r for r in refs if closed_after_write(r, _item_of(items, r)))
    candidates = [
        sorted(rs, key=lambda r: _event_at(r, items), reverse=True) for rs in by_memory.values()
    ]
    candidates.sort(key=lambda rs: _event_at(rs[0], items), reverse=True)

    kept: list[Marked] = []
    for start in range(0, len(candidates), _MARKED_PAGE):
        page = candidates[start : start + _MARKED_PAGE]
        heads = await link_store.heads_by_identity(
            org, [link_store.stored_at(rs[0]) for rs in page], scope=scope
        )
        head_at = {link_store.stored_at(h): h for h in heads}
        with derived_once():  # each head is asked for its trunk
            # `walked`: the candidates read so far, this one included
            for walked, rs in enumerate(page, start + 1):
                head = head_at.get(link_store.stored_at(rs[0]))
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
        refs = await store.refs_for_memories(org, [link_store.stored_at(head)])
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


def _coverage_tags(
    ns: str, reach: TrunkReach, *, repo_tag: str = ""
) -> list[tuple[str, RepoConfig | None]]:
    """The repositories whose coverage the caller may see for this namespace, as (`repo:`
    tag, trunk entry or None), at most 20: `repo_tag` (the request's X-Loom-Repo) first,
    then those the refs of the namespace's memories name (`reach.named`), one place each,
    by the name of their trunk, or of their tag for one not indexed here. An entry whose
    trunk the caller may not read is left out, since its coverage names the repository
    and its forge host, and so is a trunk no entry indexes any more; neither takes a
    place. A repository not indexed here is kept, its tag being all that is shown, and
    one whose remote gives no id is kept with the tag ''. `repo_tag` is always kept: the
    header is the client's, so an entry the caller may not read answers as a repository
    no entry names (None), which shows only the tag."""
    readable = reach.readable
    header = reach.tags.get(repo_tag) if repo_tag else None
    if header is not None and header.namespace not in readable:
        header = None  # the header names an entry the caller may not read
    repositories: set[str] = set()
    for name in reach.named.get(ns, ()):
        trunk = _trunk_of(reach.trunks, reach.tags, name)
        if not trunk:
            repositories.add(name)  # a repository not indexed here, named by its tag
        elif trunk in readable:
            repositories.add(trunk)
    # the header's repository, listed first: as its trunk names it, else as its tag does
    repositories.discard(header.namespace if header is not None else repo_tag)
    pairs: list[tuple[str, RepoConfig | None]] = [(repo_tag, header)] if repo_tag else []
    for name in sorted(repositories):
        if name in reach.trunks:
            cfg = reach.trunks[name]
            pairs.append((remote.entry_tag(cfg.git_remote, cfg.repo), cfg))
        else:
            pairs.append((name, None))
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
    reach = await trunk_reach(org, [ns], repo_tag=repo_tag)
    if not reach.trunks:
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
    marked, more = await marked_memories(org, ns, readable=reach.readable, limit=_HEALTH_MARKED)
    tags = _coverage_tags(ns, reach, repo_tag=repo_tag)
    coverage = await asyncio.gather(*(event_coverage(org, tag, cfg=cfg) for tag, cfg in tags))
    return EventStaleness(
        event_flagged=len(marked),
        event_flagged_lower_bound=more,
        event_flagged_rows=[sample_of(m) for m in marked[:_HEALTH_SAMPLES]],
        event_coverage=list(coverage),
    )


# --- context.pack's startup slot -----------------------------------------------------------

# The caller's own out-of-date memories the slot counts.
_SLOT_MARKED = 50  # not a setting: OutOfDateSlot.total's wire comment states this bound


def slot_items() -> int:
    """How many out-of-date memories slot 1 prints: what fits the attention section's 150
    tokens beside the instruction. Codex prints a notice as the section's first line, so
    it gets one; Claude Code shows notices outside the section and gets two."""
    return 1 if current_request_client() == "codex" else 2


async def out_of_date_slot(org: str, ns: str, *, repo_tag: str) -> OutOfDateSlot | None:
    """Slot 1 of a session start in the checkout of `repo_tag` (the request's X-Loom-Repo):
    the newest of the caller's own memories of that repository that an event made out of
    date, or, with none, the coverage gap when one is worth a line. A request narrowed to
    one user or session is listed, counted and told the gap from memories inside its read
    scope only, or told it with no memory read where none can be checked yet (the org
    indexes no repository, or the link worker is off). Its instruction names no keep
    operation (a token narrowed that way is refused `memory.verify`), and the request's
    scope decides for every form. None with no tag, while the registry is unread, or when
    the caller's grant on the repository could not be read: then no memory leaves the
    pack. Any other failed read raises."""
    from server.auth.authz import row_reach
    from server.auth.fail_closed import keeping_unverified
    from server.operations.base import Role

    if not repo_tag:
        return None
    try:
        cfg = code.entry_for_tag(org, repo_tag)
        if cfg is not None:
            # The header is the client's: an entry the caller may not read answers as a
            # repository no entry names, so neither its name nor its host is shown.
            with keeping_unverified():
                reach = await row_reach(org, cfg.namespace, Role.VIEWER)
            if reach is None:  # never a false "not indexed" line for one who may read it
                degradations.partial("identity", "code_links_unverified")
                return None
            if not reach:
                cfg = None
        trunk = cfg.namespace if cfg else ""
        coverage = await event_coverage(org, repo_tag, cfg=cfg)
        mine = await _own_marked(org, ns, trunk, repo_tag) if trunk else []
    except RegistryUnread:
        return None
    items = [
        OutOfDateItem(
            memory_key=str(m.head["memory_key"]),
            memory_id=str(m.head["mid"]),
            line=slot_line(str(m.head["memory_key"]), text_of(m.head["value"]), m.flag),
            event=m.flag,
        )
        for m in mine[: slot_items()]
    ]
    # An entry the caller may not read has no trunk here: its refs are never consulted.
    gap = None if mine else await _slot_gap(org, ns, coverage, [c for c in (trunk, repo_tag) if c])
    return OutOfDateSlot(
        items=items,
        total=len(mine),
        instruction=(
            instruction(
                not settings.auth_actually_required(), len(items), verify=not request_narrowed()
            )
            if items
            else ""
        ),
        gap=gap,
        coverage=coverage,
    )


async def _own_marked(org: str, ns: str, trunk: str, repo_tag: str) -> list[Marked]:
    """The caller's own out-of-date memories of the repository indexed in `trunk`, newest
    event first: inside the request's read scope (`marked_memories`), tagged `repo_tag`,
    the caller's by writer or in a namespace that is the caller's own, not sensitive,
    decided, and neither refuted nor set aside (the primer prints none of these). With
    sign-in a memory that records no writer is nobody's; without it every memory is the
    one user's, and a direct write records no writer."""
    from server.identity.app.namespace import namespace_is_own

    single_user = not settings.auth_actually_required()
    own_namespace = await namespace_is_own(org, ns)
    me = writer_actor()

    def own(head: Mapping[str, Any]) -> bool:
        actor = str(head["actor"] or "")
        return (
            repo_tag in (head["tags"] or ())
            and bool(actor or single_user)
            and (own_namespace or actor == me)
            and head["sensitivity"] != "high"
            # the head names its hash `sha`; row_stage reads `content_sha256`
            and memory_stage.row_stage({**head, "content_sha256": head["sha"]}) != "undecided"
            and not record_kinds.state_value(str(head["memory_type"] or ""), head["tags"] or ())
        )

    mine, _ = await marked_memories(org, ns, readable=[trunk], limit=_SLOT_MARKED, where=own)
    return mine


async def _slot_gap(
    org: str, ns: str, coverage: EventCoverage, code_namespaces: list[str]
) -> OutOfDateGap | None:
    """The slot's coverage gap when nothing is listed: only for a coverage that is not on
    and whose cause someone can fix, and only when a memory here, inside the request's
    read scope and not hidden by its labels, names this repository's PRs or issues, since
    otherwise nothing would be checked anyway. Where no such ref can exist yet (the org
    indexes no repository, or the link worker, which writes every ref, is off), it is
    shown once per namespace and cause instead. `code_namespaces`: the repository's
    readable trunk and its tag, where those refs would be."""
    gap = gap_of(coverage)
    if gap is None:
        return None
    if not _org_indexes_any(org) or not settings.memory_code_links_enabled:
        gap.once = True
        return gap
    cued = await store.has_cued_refs(org, ns, code_namespaces, scope=request_scope())
    return gap if cued else None


async def event_stale_skip_cause(org: str, ns: str, reach: TrunkReach) -> str:
    """Why `namespace.validate` skips `event_stale` here, as a coverage cause; '' when it
    runs. `repo_not_indexed` when the org indexes no repository; the first cause when
    the coverage of every repository the namespace's refs name that the caller may read
    (`reach`) is off; with no such repository, PR history or the link worker off, since
    without them no ref can mark or none is written. A failed read raises."""
    if not reach.trunks:
        return "repo_not_indexed"
    tags = _coverage_tags(ns, reach)
    coverage = await asyncio.gather(*(event_coverage(org, tag, cfg=cfg) for tag, cfg in tags))
    if coverage:
        return coverage[0].cause if all(c.state == "off" for c in coverage) else ""
    if not settings.code_pr_history_enabled:
        return "pr_history_off"
    if not settings.memory_code_links_enabled:
        return "link_worker_off"
    return ""
