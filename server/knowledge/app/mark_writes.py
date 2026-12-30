"""The one writer of mark rows, and the claim waves the anchor worker writes in.

A wave's plan is computed from rows read under its documents' claims; `write_wave`
inserts it before those claims are released, one insert per table in a fixed order:
episode versions, then open marks, then the anchors and the document links (with the
repositories' write stamps), then the parse records with the events. Marks land before
anchors: a crash in between leaves an anchor the next pass still sees as moved, so its
mark is raised again, where the other order would leave a changed anchor that never
raises. Each episode version of a document stored in a derived shadow carries the label
set and removals of the document version it describes, read under the same claims, and is
withheld from every reader once that version is not the head or another text's parse is in
force (`_episode_label`).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched

from server.code.app import memory_links as code
from server.code.app.repo_scope import repositories_by_id
from server.code.domain.index import repo_documents
from server.core import naming
from server.core.background import gather_or_cancel, gather_pair_or_cancel
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.label_scope import RowLabel
from server.core.ttl_cache import TtlCache
from server.knowledge.app import source_claims
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_rows import AnchorRow, version_after
from server.knowledge.domain.marks import BodyMarks, EpisodeKey, Mark, iso
from server.knowledge.store import (
    document_anchors,
    document_links,
    document_marks,
    document_parses,
)
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.document_marks import (
    DocIdentity,
    DocRow,
    EpisodeLabel,
    EventRow,
    MarkRow,
    OpenMarkRow,
)
from server.knowledge.store.document_parses import ParseRow, TextStamp
from server.observability.metrics import record_anchor_marks

CLAIM_WAVE = 50  # not a setting: documents the worker claims together (one path batch)
STAMP_DEBOUNCE_S = 10  # not a setting: one write stamp per repository per process this often
WRITTEN_KEY = "doc_anchors_written"  # the state key of a repository's write stamp
# how long a repository's body_marks option is reused; the anchor pass reflags open
# marks only once a change is older (`anchor_pass.BODY_MARKS_SETTLE_S`)
BODY_MARKS_TTL_S = 60  # not a setting: the anchor pass's settle time is derived from it

DocKey = tuple[str, str]  # (namespace, source_uri)

# (org, code namespace) -> stamped: the stamp's reader looks DIRTY_GRACE_S (120 s) back,
# so a stamp skipped within 10 s of one written is covered by it
_STAMPED: TtlCache[tuple[str, str], bool] = TtlCache(
    STAMP_DEBOUNCE_S, name="knowledge.anchor_write_stamps", maxsize=4096
)
# (org, repo_id) -> the repository's body_marks option
_BODY_MARKS: TtlCache[tuple[str, str], repo_documents.BodyMarks] = TtlCache(
    BODY_MARKS_TTL_S, name="knowledge.body_marks", maxsize=4096
)


@dataclass(frozen=True)
class _Transition:
    org: str
    identity: DocIdentity
    before: Mark | None
    after: Mark
    actor: str
    body_marks: BodyMarks | None = None  # a reflag's options; None: those read for the wave


@dataclass
class MarkWrites:
    """One wave's mark transitions, collected by its plans; their rows are built when the
    wave is written."""

    transitions: list[_Transition] = field(default_factory=list)

    def add(
        self, org: str, identity: DocIdentity, *, before: Mark | None, after: Mark, actor: str
    ) -> None:
        """Record one transition of a mark (`before` the open version read, None for a
        new episode) to `after`, written as `actor`."""
        self.transitions.append(_Transition(org, identity, before, after, actor))

    def reflag(
        self,
        org: str,
        identity: DocIdentity,
        row: OpenMarkRow,
        *,
        actor: str,
        body_marks: BodyMarks,
    ) -> bool:
        """Record a version of the open mark `row` holds with its flags recomputed under
        `body_marks`, past `row`'s version and with no event; False, recording nothing,
        when both flags are already those."""
        mark = document_marks.mark_of(row)
        demotes = int(marks.demotes(mark, body_marks=body_marks))
        sorts_last = int(marks.sorts_last(mark, body_marks=body_marks))
        if (demotes, sorts_last) == (row["demotes"], row["sorts_last"]):
            return False
        self.transitions.append(_Transition(org, identity, mark, mark, actor, body_marks))
        return True

    def extend(self, other: MarkWrites) -> None:
        self.transitions += other.transitions

    def __bool__(self) -> bool:
        return bool(self.transitions)

    @property
    def raised(self) -> int:
        """Parts this wave opened; a reflag (the same mark before and after) opens none."""
        return sum(len(_opened(t.after)) for t in self.transitions if t.before != t.after)

    @property
    def cleared(self) -> Counter[str]:
        """Parts this wave closed, by how."""
        return Counter(
            p["how"] for t in self.transitions for p in marks.closed_parts(t.before, t.after)
        )


def _opened(after: Mark) -> list[str]:
    """The parts `after` opened: open, and opened at its own change. A carried, reopened
    or relocated mark keeps its parts' times, so it opens none."""
    now = iso(after.changed_at)
    return [p["key"] for p in after.parts if p["closed_at"] is None and p["opened_at"] == now]


@dataclass
class WavePlan:
    """Everything one claimed wave inserts."""

    marks: MarkWrites = field(default_factory=MarkWrites)
    anchors: list[AnchorRow] = field(default_factory=list)
    parses: list[ParseRow] = field(default_factory=list)
    touched: set[tuple[str, str]] = field(default_factory=set)  # (org, code namespace) to stamp
    links: list[LinkRow] = field(default_factory=list)
    # Rows rewritten as they are, beside the transitions: the scrubbed versions of closed
    # episodes and of tombstoned open rows (a tombstoned row keeps its tombstoned_at).
    episodes: list[MarkRow] = field(default_factory=list)
    open_rows: list[OpenMarkRow] = field(default_factory=list)

    def extend(self, other: WavePlan) -> None:
        self.marks.extend(other.marks)
        self.anchors += other.anchors
        self.parses += other.parses
        self.links += other.links
        self.touched |= other.touched
        self.episodes += other.episodes
        self.open_rows += other.open_rows


@dataclass
class _Rows:
    episodes: list[MarkRow] = field(default_factory=list)
    open_rows: list[OpenMarkRow] = field(default_factory=list)
    events: list[EventRow] = field(default_factory=list)


async def body_marks_of(org: str, repo_ids: Collection[str]) -> BodyMarks:
    """Each repository's `body_marks` option, from its `repo_documents` state row, reused
    for BODY_MARKS_TTL_S; a repository without the row reads BODY_MARKS_DEFAULT.
    RegistryUnread propagates."""
    out = {rid: v for rid in repo_ids if (v := _BODY_MARKS.get((org, rid))) is not None}
    missing = [rid for rid in repo_ids if rid not in out]
    if not missing:
        return out
    by_id = repositories_by_id(org)
    cns = {rid: by_id[rid].code_namespace for rid in missing if rid in by_id}
    states = await code.index_states([(org, ns) for ns in cns.values()], [repo_documents.STATE_KEY])
    for rid in missing:
        entry = states.get((org, cns.get(rid, "")), {}).get(repo_documents.STATE_KEY)
        options = repo_documents.parse(entry.get("detail")) if entry else None
        out[rid] = options.body_marks if options else repo_documents.BODY_MARKS_DEFAULT
        _BODY_MARKS.put((org, rid), out[rid])
    return out


async def _wave_body_marks(writes: MarkWrites) -> dict[str, BodyMarks]:
    """org -> the options of the repositories the wave's marks name."""
    named: dict[str, set[str]] = defaultdict(set)
    for t in writes.transitions:
        if t.body_marks is None:
            named[t.org].update(t.after.repo_ids)
    return {org: await body_marks_of(org, ids) for org, ids in named.items()}


OpenKey = tuple[str, ...]  # (org, namespace, source_uri, section_key, cause)


def _open_key(org: str, m: Mark) -> OpenKey:
    return (org, m.namespace, m.source_uri, m.section_key, m.cause)


def _unread_keys(writes: MarkWrites) -> list[OpenKey]:
    """The open keys a transition writes without having read their open row: a new
    episode, a carried or reopened mark, a relocated mark's new key."""
    return [
        _open_key(t.org, t.after)
        for t in writes.transitions
        if t.before is None or t.before.section_key != t.after.section_key
    ]


async def _floors(keys: Sequence[OpenKey]) -> dict[OpenKey, int]:
    """The newest version of each of `keys`, tombstones included: a closed mark's dead row
    may stand above this writer's clock (another replica's runs ahead), and a new open
    row below it would read closed."""
    by_org: dict[str, list[tuple[str, ...]]] = defaultdict(list)
    for k in keys:
        by_org[k[0]].append(k[1:])
    out: dict[OpenKey, int] = {}
    with sequential_reads():
        for org, wanted in by_org.items():
            found = await document_marks.open_key_versions(org, wanted)
            out |= {(org, *k): v for k, v in found.items()}
    return out


_NO_LABEL: RowLabel = (0, ())
# A document's address: (org, namespace, source_uri).
_Address = tuple[str, str, str]


@dataclass(frozen=True)
class _ShadowLabels:
    """What the episode versions of a wave's shadow documents are labelled from: each
    document's head's label (`heads`), the label columns of each episode's newest stored
    version (`stored`), the documents whose parse in force, the one the wave writes or else
    the stored one, was taken from their head's text (`parsed`) and those whose live parse
    in force was taken from another text (`stale`), and for each of those with an episode
    the wave writes that has no stored version, the label of the version that parse was
    taken from (`described`)."""

    heads: Mapping[_Address, RowLabel] = field(default_factory=dict)
    stored: Mapping[EpisodeKey, EpisodeLabel] = field(default_factory=dict)
    parsed: frozenset[_Address] = frozenset()
    stale: frozenset[_Address] = frozenset()
    described: Mapping[_Address, RowLabel] = field(default_factory=dict)


def _episode_key(org: str, m: Mark) -> EpisodeKey:
    return (org, m.namespace, m.source_uri, m.cause, m.mark_id)


def _address(org: str, m: Mark) -> _Address:
    return (org, m.namespace, m.source_uri)


async def _shadow_labels(writes: MarkWrites, parses: Sequence[ParseRow]) -> _ShadowLabels:
    """The labels of the documents stored in a derived shadow that a transition of `writes`
    names, read under the wave's claims, so they are those the wave's plan read, three reads
    at once: the label set, removals and text hash of each document's head as a write reads
    its own (`documents.mark_label_heads`), a deleted head included (a tombstone carries the
    label of the document it replaced), one read for the documents of each shadow; and at
    sequential consistency, the label columns of their episodes' newest stored versions, one
    read for each org; and which text the stored parse of each document `parses` holds no
    record of was taken from, one read for each org. Then, only for the documents whose
    parse in force was taken from another text and that hold an episode the wave writes with
    no stored version, the label of the version that parse was taken from, one read for each
    org. A document with no head has none. A target's document reads nothing: its episodes
    carry no label."""
    wanted: dict[tuple[str, str], set[str]] = defaultdict(set)
    episodes: set[EpisodeKey] = set()
    for t in writes.transitions:
        if naming.is_shadow(t.after.namespace):
            wanted[(t.org, t.after.namespace)].add(t.after.source_uri)
            episodes.add(_episode_key(t.org, t.after))
    if not wanted:
        return _ShadowLabels()
    written: dict[_Address, TextStamp] = {
        (p["org"], p["namespace"], p["source_uri"]): p for p in parses
    }
    unread: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for (org, ns), uris in wanted.items():
        unread[org] |= {(ns, uri) for uri in uris if (org, ns, uri) not in written}
    groups = sorted(wanted.items())
    orgs = sorted(org for org, keys in unread.items() if keys)
    documents = gather_pair_or_cancel(
        gather_or_cancel(
            *(documents_repo.mark_label_heads(org, ns, sorted(uris)) for (org, ns), uris in groups)
        ),
        gather_or_cancel(*(document_parses.text_stamps(org, sorted(unread[org])) for org in orgs)),
    )
    (heads, stamps), stored = await gather_pair_or_cancel(
        documents, document_marks.episode_labels(sorted(episodes))
    )
    head_rows = {
        (org, ns, uri): row
        for ((org, ns), _), found in zip(groups, heads, strict=True)
        for uri, row in found.items()
    }
    in_force = written | {
        (org, *key): stamp
        for org, found in zip(orgs, stamps, strict=True)
        for key, stamp in found.items()
    }
    parsed = frozenset(
        a
        for a, r in head_rows.items()
        if document_parses.is_current(
            in_force.get(a),
            content_sha256=str(r.get("content_sha256") or ""),
            version=int(r["version"]),
        )
    )
    stale = frozenset(
        a for a, rec in in_force.items() if rec["tombstoned_at"] is None and a not in parsed
    )
    unborn = {k[:3] for k in episodes if k not in stored} & stale
    return _ShadowLabels(
        heads={
            a: (int(r.get("label_set_id") or 0), tuple(r.get("reach_removed") or ()))
            for a, r in head_rows.items()
        },
        stored=stored,
        parsed=parsed,
        stale=stale,
        described=await _described({a: in_force[a]["doc_version"] for a in sorted(unborn)}),
    )


async def _described(versions: Mapping[_Address, int]) -> dict[_Address, RowLabel]:
    """address -> the label of the version of `versions` its document's parse in force was
    taken from (`documents.labels_of_versions`), one read for each org; an address whose
    version's label no stored row names is absent."""
    by_org: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    for (org, ns, uri), version in versions.items():
        by_org[org].append((ns, uri, version))
    orgs = sorted(by_org)
    found = await gather_or_cancel(
        *(documents_repo.labels_of_versions(org, by_org[org]) for org in orgs)
    )
    return {
        (org, ns, uri): labels[(ns, uri, version)]
        for org, labels in zip(orgs, found, strict=True)
        for ns, uri, version in by_org[org]
        if (ns, uri, version) in labels
    }


def _episode_label(
    t: _Transition, labels: _ShadowLabels, given: Mapping[EpisodeKey, EpisodeLabel]
) -> EpisodeLabel:
    """The label columns `t`'s episode version takes. In a namespace, none. In a derived
    shadow, whose address holds in turn documents of other label sets, the label of the
    document version the episode describes, served to that label's readers only while
    every version of the episode is the head's own. An episode whose newest version,
    stored or given earlier in this wave, carries a label keeps it, withheld once it is
    withheld, once another label is the head's, or once another text's parse is in force,
    whose sections and anchors a pass then reads (the head's write stored its marks and
    failed before its parse). Otherwise the episode takes the head's label, served when
    `t` opens it and the parse in force was taken from the head's text; withheld when an
    erasure took the episode's stored versions and left its open mark; and when another
    text's parse is in force, the label of the version that parse was taken from in its
    place, withheld, or none when no stored row names it. An open mark of the document a
    head replaced can stay at the address for the head's wave (that document's delete
    effects deferred, or a writer who reads both labels rewrote it under another), and
    until the head's parse lands the anchors and sections a pass reads are the replaced
    document's: such an episode is withheld, and its label still names the version it
    describes, so a reach erasure of that version finds it once its versions merge."""
    if not naming.is_shadow(t.after.namespace):
        return document_marks.UNLABELLED
    address = _address(t.org, t.after)
    head = labels.heads.get(address)
    key = _episode_key(t.org, t.after)
    prior = given.get(key, labels.stored.get(key))
    if prior is not None:
        kept = not prior.withheld and prior.label == head and address not in labels.stale
        return EpisodeLabel(prior.label, withheld=not kept)
    if address in labels.stale:
        return EpisodeLabel(labels.described.get(address, _NO_LABEL), withheld=True)
    served = address in labels.parsed and t.before is None
    return EpisodeLabel(head or _NO_LABEL, withheld=not served)


def _rows(
    writes: MarkWrites,
    options: Mapping[str, BodyMarks],
    at: datetime,
    floors: Mapping[OpenKey, int],
    labels: _ShadowLabels,
) -> _Rows:
    """The rows of every transition: one episode version and one open-state version each
    (the version past the one read, past the open key's newest when its row was not read,
    and past a version this wave already gave the key, as when a write closes a section's
    mark and opens a new episode there), a tombstone of a relocated mark's old open key,
    and the events. An episode version takes its label as `_episode_label` gives it."""
    out = _Rows()
    given: dict[OpenKey, int] = {}
    labelled: dict[EpisodeKey, EpisodeLabel] = {}
    for t in writes.transitions:
        key = _open_key(t.org, t.after)
        floor = max(floors.get(key, 0), given.get(key, 0))
        version = version_after(
            max(t.before.version if t.before else 0, t.after.version, floor), at
        )
        given[key] = version
        body_marks = t.body_marks if t.body_marks is not None else options.get(t.org, {})
        label = labelled[_episode_key(t.org, t.after)] = _episode_label(t, labels, labelled)
        whose = DocRow(t.org, t.identity, t.actor, body_marks, version, label)
        out.episodes.append(document_marks.mark_row(t.after, whose))
        out.open_rows.append(document_marks.open_row(t.after, whose))
        if t.before is not None and t.before.section_key != t.after.section_key:
            out.open_rows.append(document_marks.open_row(t.before, whose, tombstoned_at=at))
            given[_open_key(t.org, t.before)] = version
        out.events += document_marks.event_rows(
            t.before, t.after, org=t.org, identity=t.identity, actor=t.actor
        )
    return out


def _stamps(plan: WavePlan) -> dict[tuple[str, str], tuple[str, str]]:
    """The write stamps of the repositories this wave's anchors touched, but those
    stamped by this process within STAMP_DEBOUNCE_S."""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for pair in sorted(plan.touched):
        if pair[1] and _STAMPED.get(pair) is None:
            newest = max(
                (a["version"] for a in plan.anchors if (a["org"], a["code_namespace"]) == pair),
                default=0,
            )
            out[pair] = (str(newest), "")
    return out


async def _stamp(stamps: dict[tuple[str, str], tuple[str, str]]) -> None:
    await code.write_states(WRITTEN_KEY, stamps)
    for pair in stamps:
        _STAMPED.put(pair, True)


async def write_wave(plan: WavePlan, *, at: datetime | None = None) -> None:
    """Insert `plan` under the caller's claims: one insert per non-empty table, in four
    steps: episode versions; open marks; anchors and edges with the write stamps; parse
    records with the events. Each episode version of a document stored in a derived shadow
    carries the label of the document version it describes, withheld from every reader
    unless that version is the head's and its parse is in force (`_episode_label`); a row
    `plan.episodes` rewrites keeps its own. Counts the parts raised and cleared once for
    the wave."""
    floors = await _floors(_unread_keys(plan.marks)) if plan.marks else {}
    options = await _wave_body_marks(plan.marks)
    labels = await _shadow_labels(plan.marks, plan.parses)
    rows = _rows(plan.marks, options, at or naive_utc_now_ms(), floors, labels)
    await document_marks.insert(document_marks.EPISODES, rows.episodes + plan.episodes)
    await document_marks.insert(document_marks.OPEN, rows.open_rows + plan.open_rows)
    stamps = _stamps(plan)
    await gather_or_cancel(
        document_anchors.insert(plan.anchors),
        document_links.insert(plan.links),
        *([_stamp(stamps)] if stamps else []),
    )
    await gather_or_cancel(
        document_parses.insert(plan.parses),
        document_marks.insert(document_marks.EVENTS, rows.events),
    )
    if plan.marks:
        record_anchor_marks(plan.marks.raised, cleared=plan.marks.cleared)


@asynccontextmanager
async def claimed_wave(org: str, keys: Sequence[DocKey]) -> AsyncIterator[list[DocKey]]:
    """The documents of `keys` this task holds for the block, sorted: those a hold of the
    current task already covers (never taken again), plus the rest taken together waiting
    for none; when that take is refused, each of the rest is taken alone and a busy one is
    left out. Every claim taken here is released when the block exits."""
    held = source_claims.held_keys(org, keys)
    rest = sorted(set(keys) - held)
    async with AsyncExitStack() as stack:
        if not rest or await stack.enter_async_context(
            source_claims.claim_keys(org, rest, wait_s=0)
        ):
            taken = rest
        else:
            taken = [
                k
                for k in rest
                if await stack.enter_async_context(source_claims.claim_source(org, *k, wait_s=0))
            ]
        yield sorted(held | set(taken))


async def for_each_claimed_wave(
    org: str,
    docs: Iterable[DocKey],
    plan: Callable[[list[DocKey]], Awaitable[WavePlan]],
    *,
    wave_max: int = CLAIM_WAVE,
) -> list[DocKey]:
    """For waves of at most `wave_max` documents sorted across namespaces: claim the wave,
    run `plan` on the documents held, and write its plan before the claims are released.
    Returns the documents another holder kept. `plan` reads and decides; it never
    inserts."""
    busy: list[DocKey] = []
    for wave in batched(sorted(set(docs)), wave_max):
        async with claimed_wave(org, list(wave)) as held:
            busy += [k for k in wave if k not in held]
            if held:
                with sequential_reads():
                    p = await plan(held)
                await write_wave(p)
    return busy
