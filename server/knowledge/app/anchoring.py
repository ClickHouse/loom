"""Parse a published revision and record its sections and anchors.

`plan_revision` runs under the document's claim, after the publish, and inserts nothing:
it reads the previous parse record and the stored anchor rows, parses the text, resolves
the declarations that need it on the code index of the repositories the writer reads,
and merges the result (`anchor_plan.plan`). The plans of a wave share their record and
scope reads (`WaveReads`). `write_plans` inserts a wave's plans, one insert per table,
anchors before parse records: the record is the next write's previous revision, so it
lands last. A metadata-only write in an unchanged scope plans nothing.

Resolution reads only repositories the writer reads. A declaration in one the writer
cannot read is stored refused (`resolvable = 0`), as is one found in none they read when
the scope names one they cannot read; a row another writer resolved there is kept. The
record stores the warnings its rows draw, whoever resolved them; the write answers a
writer who does not read every scope repository as an unknown repository would, so the
rows another writer resolved there tell them nothing.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any, TypeGuard, cast

from server.code.app import memory_links
from server.code.app.repo_scope import (
    AnchorTarget,
    anchor_targets,
    namespace_repo_tag,
    repositories_by_id,
    resolve_repository,
    trunk_namespace_of,
)
from server.code.domain.anchor import Definition, bare_name, names_symbol
from server.code.domain.anchor_globs import stored_name
from server.code.domain.declaration import CONTAINER_KINDS
from server.code.domain.index.remote import repo_id_of
from server.core.ch import sequential_reads
from server.core.tombstone_purge import TOMBSTONE_DAYS
from server.knowledge.app.mark_writes import MarkWrites, WavePlan, write_wave
from server.knowledge.domain import anchor_grammar as grammar
from server.knowledge.domain.anchor_grammar import (
    AnchorRules,
    AnchorWarning,
    Declared,
    ParsedDocument,
    RepoScope,
)
from server.knowledge.domain.anchor_plan import (
    AnchorPlan,
    AnchorRowIn,
    MarkPlanInput,
    PlanInput,
    Wanted,
    plan,
    plan_marks,
    to_resolve,
)
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row, tombstones, version_after
from server.knowledge.domain.frontmatter import Frontmatter, read_frontmatter
from server.knowledge.domain.marks import (
    Close,
    CloseHow,
    Mark,
    actor_kind,
    carried_open,
    close_parts,
    open_parts,
    reopened,
    write_channel,
)
from server.knowledge.domain.section_split import frontmatter_block
from server.knowledge.domain.sections import DOCUMENT_KEY, SectionLookup, from_record
from server.knowledge.domain.sections import to_record as sections_to_record
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR, SYNC_WORKER_ACTOR
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.document_parses import ParseRow
from server.knowledge.store.documents import DocumentRow

# not a setting: above this many characters a parse runs off the event loop
_PARSE_IN_THREAD_CHARS = 16_384
# not a setting: above this many characters a frontmatter is read off the event loop; the
# pure-Python YAML loader takes about as long for these as a parse for the bound above
_FRONTMATTER_IN_THREAD_CHARS = 2_048

WriterReads = Callable[[str], Awaitable[bool]]


@dataclass(frozen=True)
class AnchorOutcome:
    """What a write answers about its anchors."""

    warnings: list[AnchorWarning] = field(default_factory=list)
    properties_skipped: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RevisionPlan:
    """Everything one document's anchoring inserts."""

    namespace: str
    source_uri: str
    anchors: list[AnchorRow]  # new rows, versions and tombstones
    parse: ParseRow | None  # None: the record stays current (a metadata-only write)
    outcome: AnchorOutcome
    anchor_commit: Mapping[str, str] = field(default_factory=dict)  # code namespace -> commit
    read_index: bool = False  # resolution read a repository's code index
    marks: MarkWrites = field(default_factory=MarkWrites)  # the marks this write closes or opens


@dataclass(frozen=True)
class _Index:
    """What resolution read of one repository's index."""

    repo_id: str
    code_namespace: str
    head: str
    by_name: Mapping[str, list[Definition]]
    defined: Mapping[str, set[str]]  # path -> the names of by_name defined there
    present: set[str]
    globs: set[int]


def frontmatter_repo_id(org: str, ref: str) -> str:
    """The id of the repository a `loom-repo:` value names: an id form needs no registry,
    any other spelling is looked up; '' when none is configured. RegistryUnread
    propagates: an unread registry never reads as an unknown name."""
    if rid := repo_id_of(ref):
        return rid
    found = resolve_repository(org, ref)
    return found.repo_id if found is not None else ""


def _trunk_repo(org: str, namespace: str) -> str:
    """The id of the repository whose trunk code namespace `namespace` is; ''."""
    if trunk_namespace_of(org, namespace) != namespace:
        return ""
    return namespace_repo_tag(org, namespace).removeprefix("repo:")


def worker_reads(org: str, namespace: str, row: DocumentRow, scope: RepoScope) -> WriterReads:
    """What a write without a principal may resolve against: the trunk a document is a
    file of, and the tagged repositories of a source sync's copy."""
    trunk = trunk_namespace_of(org, namespace) == namespace

    async def reads(code_namespace: str) -> bool:
        if trunk and code_namespace == namespace:
            return True
        return row.actor == SYNC_WORKER_ACTOR and scope.via == "tag"

    return reads


@dataclass(frozen=True)
class _ScopeInputs:
    """What beside the text decides a document's repository scope, read once a write."""

    trunk_repo: str  # the repository whose trunk the document is a file of; ''
    frontmatter_repo_id: str  # the repository its `loom-repo:` names; ''

    @classmethod
    def of(cls, org: str, namespace: str, fm: Frontmatter) -> _ScopeInputs:
        fid = frontmatter_repo_id(org, fm.repo) if fm.repo else ""
        return cls(_trunk_repo(org, namespace), fid)

    def scope(self, row: DocumentRow, fm: Frontmatter) -> RepoScope:
        """The scope the parse will find, capped as it caps it."""
        return grammar.capped_scope(
            grammar.repository_scope(
                trunk_repo=self.trunk_repo,
                tags=row.tags,
                frontmatter_repo=fm.repo,
                frontmatter_repo_id=self.frontmatter_repo_id,
            )
        )


def _rules(targets: Mapping[str, AnchorTarget]) -> AnchorRules:
    return AnchorRules(frozenset(rid for rid, t in targets.items() if t.head))


async def rules_digest(org: str, repo_ids: Sequence[str]) -> str:
    """The rules digest a parse of a document scoped to `repo_ids` would store now."""
    return _rules(await anchor_targets(org, repo_ids)).digest()


def decode_warnings(text: str) -> list[AnchorWarning]:
    """The warnings a parse record stores."""
    return [AnchorWarning(**w) for w in json.loads(text or "[]")]


def _unknown_now_readable(org: str, rec: ParseRow, readable: Collection[str]) -> bool:
    """Whether a repository a stored `repository_unknown` warning names is one the writer
    reads now (`readable`, repo ids): the record then holds refused rows this writer can
    resolve."""
    return any(
        w.code == "repository_unknown"
        and bool(w.declared)
        and frontmatter_repo_id(org, w.declared) in readable
        for w in decode_warnings(rec["anchor_warnings"])
    )


def _current(
    org: str,
    row: DocumentRow,
    rec: ParseRow | None,
    *,
    scope: RepoScope,
    rules: AnchorRules,
    readable: Collection[str],
) -> ParseRow | None:
    """The stored record when it already says everything this revision would: the same
    title and text (`content_sha256` hashes both), parse version, inputs, rules and
    scope, and no refused repository the writer now reads; else None."""
    if rec is None or not document_parses.is_current(
        rec, content_sha256=row.content_sha256, version=row.version
    ):
        return None
    same = (
        rec["parse_version"] >= grammar.PARSE_VERSION
        and rec["inputs_sha256"] == grammar.row_inputs(row.tags)
        and rec["rules_digest"] == rules.digest()
        and list(scope.repo_ids) == list(rec["repo_ids"])
    )
    return rec if same and not _unknown_now_readable(org, rec, readable) else None


def _unchanged(row: DocumentRow, rec: ParseRow, warnings: list[AnchorWarning]) -> RevisionPlan:
    """The plan of a write its current record already describes: nothing to insert."""
    outcome = AnchorOutcome(warnings, list(rec["properties_skipped"]))
    return RevisionPlan(row.namespace, row.source_uri, anchors=[], parse=None, outcome=outcome)


class WaveReads:
    """The reads the plans of one wave share: every document's parse record, read before
    the plans start with one statement per namespace, and each repository scope's anchor
    targets, read once for all the plans that name it."""

    def __init__(self, records: Mapping[tuple[str, str, str], ParseRow]) -> None:
        self._records = records  # (org, namespace, source_uri) -> its record
        self._targets: dict[tuple[str, tuple[str, ...]], dict[str, AnchorTarget]] = {}
        # Concurrent plans of one scope wait for the first one's read.
        self._reading: defaultdict[tuple[str, tuple[str, ...]], asyncio.Lock] = defaultdict(
            asyncio.Lock
        )

    @classmethod
    async def read(cls, documents: Iterable[tuple[str, str, str]]) -> WaveReads:
        """The records of `documents`, each an (org, namespace, source_uri)."""
        uris: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
        for org, ns, uri in documents:
            uris[org, ns].append(uri)
        with sequential_reads():
            found = await asyncio.gather(
                *(document_parses.records(org, ns, u) for (org, ns), u in uris.items())
            )
        return cls(
            {
                (org, ns, uri): rec
                for (org, ns), recs in zip(uris, found, strict=True)
                for uri, rec in recs.items()
            }
        )

    def record(self, org: str, namespace: str, source_uri: str) -> ParseRow | None:
        return self._records.get((org, namespace, source_uri))

    async def targets(self, org: str, repo_ids: Sequence[str]) -> Mapping[str, AnchorTarget]:
        key = (org, tuple(repo_ids))
        async with self._reading[key]:
            if key not in self._targets:
                self._targets[key] = await anchor_targets(org, repo_ids)
        return self._targets[key]


async def plan_revision(
    row: DocumentRow,
    *,
    writer: str,
    writer_reads: WriterReads | None,
    at: datetime,
    prior: DocumentRow | None = None,
    wave: WaveReads | None = None,
    close: Close | None = None,
) -> RevisionPlan:
    """What anchoring `row` (just published, under its claim) inserts. Reads only.
    `writer_reads` says whether the writer reads a code namespace; None for a write no
    principal makes, which reads what `worker_reads` allows. `wave`: the reads of the
    wave `row` is planned in; without one, the plan reads its own. `close` is how the
    parts this revision closes read (`close_of(row, writer, at)` unless given)."""
    org, ns, uri = row.org, row.namespace, row.source_uri
    wave = wave or await WaveReads.read([(org, ns, uri)])
    rec = wave.record(org, ns, uri)
    fm = await _frontmatter(row.content)
    inputs = _ScopeInputs.of(org, ns, fm)
    scope = inputs.scope(row, fm)
    targets = await wave.targets(org, scope.repo_ids)
    rules = _rules(targets)
    readable = await _readable(targets, writer_reads or worker_reads(org, ns, row, scope))
    reads_scope = not _unread(scope, readable)
    current = _current(org, row, rec, scope=scope, rules=rules, readable=readable)
    if current is not None and reads_scope:
        return _unchanged(row, current, decode_warnings(current["anchor_warnings"]))
    parsed, stored = await _parsed_and_stored(row, fm, inputs, rec, prior, scope)
    if current is not None:  # the record's warnings may name what this writer cannot read
        return _unchanged(row, current, _answered(parsed, stored.anchors, readable))
    return await _plan_parsed(
        row,
        parsed,
        stored,
        rec,
        targets,
        readable,
        rules,
        writer=writer,
        at=at,
        close=close or close_of(row, writer, at),
    )


async def _frontmatter(text: str) -> Frontmatter:
    yaml_start, yaml_end, _ = frontmatter_block(text)
    if yaml_end - yaml_start > _FRONTMATTER_IN_THREAD_CHARS:
        return await asyncio.to_thread(read_frontmatter, text)
    return read_frontmatter(text)


@dataclass(frozen=True)
class _Stored:
    """What the document holds now: its anchor rows, tombstones included, and its open
    marks."""

    anchors: list[AnchorRow]
    marks: list[Mark]


async def _parsed_and_stored(
    row: DocumentRow,
    fm: Frontmatter,
    inputs: _ScopeInputs,
    rec: ParseRow | None,
    prior: DocumentRow | None,
    scope: RepoScope,
) -> tuple[ParsedDocument, _Stored]:
    """The parse and what it merges with. The rows and open marks are read beside the
    parse when the record holds anchors, else only the rows once the text declares some
    (a tombstone of an earlier one may hold its key): a document without anchors costs
    no read, and holds no open mark, since the write that left it none closed them."""
    parse = _parse(row, fm, inputs, rec, prior)
    if _holds_anchors(rec):
        parsed, anchors, marks = await asyncio.gather(
            parse, _stored(row, rec, scope), _open_marks(rec)
        )
        return parsed, _Stored(anchors, marks)
    parsed = await parse
    return parsed, _Stored(await _stored(row, rec, scope) if parsed.explicit else [], [])


def _holds_anchors(rec: ParseRow | None) -> TypeGuard[ParseRow]:
    """Whether `rec` counts anchor rows of its document: every row a parse writes is one
    of its `explicit_anchors`."""
    return rec is not None and rec["explicit_anchors"] > 0


async def _open_marks(rec: ParseRow) -> list[Mark]:
    key = (rec["namespace"], rec["source_uri"])
    with sequential_reads():
        found = await document_marks.open_of_documents(rec["org"], [key])
    return found.get(key, [])


def close_of(row: DocumentRow, writer: str, at: datetime) -> Close:
    """How a write of `row` by `writer` closes the parts it closes: its revision, and for
    a repository document the commit that last changed the file and its author. Only the
    repository documents mirror writes those: another writer's metadata keys of the same
    names are not read, so no client names the commit a close records."""
    meta = json.loads(row.metadata or "{}") if row.actor == REPO_DOCUMENTS_ACTOR else {}
    return Close(
        how="text_changed",
        by=writer,
        by_kind=actor_kind(writer),
        channel=write_channel(writer),
        at=at,
        revision=row.revision,
        commit=str(meta.get("repo_commit_changed") or ""),
        commit_author=str(meta.get("repo_commit_author") or ""),
    )


def _mark_writes(
    org: str, identity: DocIdentity, changes: Sequence[tuple[Mark | None, Mark]], *, actor: str
) -> MarkWrites:
    out = MarkWrites()
    for before, after in changes:
        out.add(org, identity, before=before, after=after, actor=actor)
    return out


async def _parse(
    row: DocumentRow,
    fm: Frontmatter,
    inputs: _ScopeInputs,
    rec: ParseRow | None,
    prior: DocumentRow | None,
) -> ParsedDocument:
    previous = from_record(rec["sections"]) if rec is not None else []
    same_text = (
        prior is not None and rec is not None and prior.content_sha256 == rec["content_sha256"]
    )
    kwargs: dict[str, Any] = {
        "text": row.content,
        "frontmatter": fm,
        "source_uri": row.source_uri,
        "tags": row.tags,
        "trunk_repo": inputs.trunk_repo,
        "frontmatter_repo_id": inputs.frontmatter_repo_id,
        "previous_sections": previous,
        "previous_text": prior.content if same_text and prior is not None else "",
    }
    if len(row.content) > _PARSE_IN_THREAD_CHARS:
        return await asyncio.to_thread(lambda: grammar.parse_document(**kwargs))
    return grammar.parse_document(**kwargs)


def _code_namespaces(org: str, repo_ids: Sequence[str]) -> set[str]:
    """The trunk code namespaces of the configured repositories among `repo_ids`; the
    registry is not read for none."""
    if not repo_ids:
        return set()
    by_id = repositories_by_id(org)
    return {by_id[rid].code_namespace for rid in repo_ids if rid in by_id}


async def _stored(row: DocumentRow, rec: ParseRow | None, scope: RepoScope) -> list[AnchorRow]:
    """The document's stored rows, tombstones included, in every repository its previous
    record or its scope now names, and in none ('')."""
    ids = [*scope.repo_ids, *(rec["repo_ids"] if rec is not None else [])]
    cns = _code_namespaces(row.org, ids) | {""}
    with sequential_reads():
        found = await document_anchors.for_documents(
            row.org, row.namespace, [row.source_uri], code_namespaces=sorted(cns)
        )
    return found.get(row.source_uri, [])


async def _readable(
    targets: Mapping[str, AnchorTarget], writer_reads: WriterReads
) -> dict[str, AnchorTarget]:
    ids = list(targets)
    answers = await asyncio.gather(
        *(writer_reads(targets[rid].repository.code_namespace) for rid in ids)
    )
    return {rid: targets[rid] for rid, ok in zip(ids, answers, strict=True) if ok}


def _anchor_commit(row: DocumentRow, heads: Mapping[str, _Head]) -> dict[str, str]:
    """code namespace -> the commit re-anchored rows take: the repository documents
    mirror's own commit for a copy in its trunk, else the head resolution read."""
    commits = {h.code_namespace: h.commit for h in heads.values()}
    if row.actor == REPO_DOCUMENTS_ACTOR and row.namespace in commits:
        commit = str(json.loads(row.metadata or "{}").get("repo_commit") or "")
        if commit:
            commits[row.namespace] = commit
    return commits


@dataclass(frozen=True)
class _Head:
    code_namespace: str
    commit: str  # the fetched tip, else the indexed head


async def _plan_parsed(
    row: DocumentRow,
    parsed: ParsedDocument,
    stored: _Stored,
    rec: ParseRow | None,
    targets: Mapping[str, AnchorTarget],
    readable: Mapping[str, AnchorTarget],
    rules: AnchorRules,
    *,
    writer: str,
    at: datetime,
    close: Close,
) -> RevisionPlan:
    heads = {
        rid: _Head(t.repository.code_namespace, t.tip or t.head)
        for rid, t in readable.items()
        if t.head
    }
    refused = _unread(parsed.scope, readable)
    unread = frozenset(targets[rid].repository.code_namespace for rid in refused if rid in targets)
    inp = _plan_input(
        row, parsed, stored.anchors, rec, rules, _anchor_commit(row, heads), writer, unread
    )
    need = to_resolve(inp)
    wanted = {w.anchor_key for w in need.explicit}
    explicit = [d for d in parsed.explicit if d.anchor_key in wanted]
    resolved = await resolve_anchors(
        row.org,
        parsed,
        explicit,
        heads={rid: h.commit for rid, h in heads.items()},
        readable=set(readable),
        targets=targets,
    )
    merged = plan(inp, resolved, at=at)
    marked = plan_marks(_mark_input(row, parsed, rec, merged, inp, stored.marks, close), at=at)
    warnings = _warnings(parsed, merged.live, refused)
    if refused:
        answered = _answered(parsed, merged.live, readable, {r["anchor_key"] for r in resolved})
    else:
        answered = warnings
    identity = DocIdentity(row.agent, row.user_id, row.session_id)
    return RevisionPlan(
        row.namespace,
        row.source_uri,
        anchors=marked.anchors,
        parse=record_of(row, parsed, rules, warnings, writer=writer, at=at, rec=rec),
        outcome=AnchorOutcome(answered, list(parsed.frontmatter.skipped)),
        anchor_commit=inp.anchor_commit,
        read_index=bool(explicit and heads),
        marks=_mark_writes(row.org, identity, marked.changes, actor=writer),
    )


def _mark_input(
    row: DocumentRow,
    parsed: ParsedDocument,
    rec: ParseRow | None,
    merged: AnchorPlan,
    inp: PlanInput,
    open_marks: Sequence[Mark],
    close: Close,
) -> MarkPlanInput:
    live_rec = rec if rec is not None and rec["tombstoned_at"] is None else None
    previous = from_record(live_rec["sections"]) if live_rec is not None else []
    return MarkPlanInput(
        org=row.org,
        namespace=row.namespace,
        source_uri=row.source_uri,
        anchor_plan=merged,
        sections_after=parsed.sections,
        previous_tokens={s.key: s.token_sha256 for s in previous},
        open_marks=open_marks,
        anchor_commit=inp.anchor_commit,
        close=close,
        doc_version=row.version,
    )


def _plan_input(
    row: DocumentRow,
    parsed: ParsedDocument,
    stored: list[AnchorRow],
    rec: ParseRow | None,
    rules: AnchorRules,
    anchor_commit: Mapping[str, str],
    writer: str,
    unread: frozenset[str],
) -> PlanInput:
    """What the merge reads; every version it writes carries `writer`, the actor of this
    write."""
    live_rec = rec if rec is not None and rec["tombstoned_at"] is None else None
    previous = from_record(live_rec["sections"]) if live_rec is not None else []
    return PlanInput(
        identity={
            "org": row.org,
            "namespace": row.namespace,
            "source_uri": row.source_uri,
            "agent": row.agent,
            "user_id": row.user_id,
            "session_id": row.session_id,
            "actor": writer,
        },
        sections=parsed.sections,
        previous_hashes={s.key: s.text_hash for s in previous},
        previous_scope=tuple(live_rec["repo_ids"]) if live_rec is not None else None,
        scope=parsed.scope.repo_ids,
        text_changed=not document_parses.is_current(
            live_rec, content_sha256=row.content_sha256, version=row.version
        ),
        rules_changed=live_rec is not None and live_rec["rules_digest"] != rules.digest(),
        wanted=[
            Wanted(d.anchor_key, d.section_key, d.channel, d.kind, d.declared)
            for d in parsed.explicit
        ],
        stored=stored,
        anchor_commit=anchor_commit,
        unread=unread,
    )


async def _read_index(
    org: str,
    repo_id: str,
    code_namespace: str,
    head: str,
    explicit: Sequence[Declared],
    names: Sequence[str],
) -> _Index:
    files = sorted({d.path for d in explicit if d.kind == "file"})
    globs = [(d.glob.prefix, d.glob.re2) for d in explicit if d.glob is not None]
    found, present, hits = await asyncio.gather(
        memory_links.candidates(org, code_namespace, names=list(names)) if names else _ready([]),
        memory_links.present_paths(org, code_namespace, files) if files else _ready(set()),
        memory_links.glob_hits(org, code_namespace, globs) if globs else _ready(set()),
    )
    by_name: dict[str, list[Definition]] = {}
    defined: dict[str, set[str]] = {}
    for c in found:
        name = c.name or bare_name(c.qualified_name)
        by_name.setdefault(name, []).append(c)
        defined.setdefault(c.path, set()).add(name)
    return _Index(repo_id, code_namespace, head, by_name, defined, present, hits)


async def _ready[T](value: T) -> T:
    """`value`, in a gather slot whose read is not needed."""
    return value


def _index_names(parsed: ParsedDocument, explicit: Sequence[Declared]) -> list[str]:
    """The bare names resolution looks up: every symbol's, and the names the sections of
    section-level file anchors cite (a file anchor tracks those its file defines)."""
    names = {bare_name(d.name) for d in explicit if d.kind == "symbol"}
    for d in explicit:
        if d.kind == "file" and d.section_key != DOCUMENT_KEY:
            names.update(parsed.cited.get(d.section_key, ()))
    return sorted(names)


async def resolve_anchors(
    org: str,
    parsed: ParsedDocument,
    explicit: Sequence[Declared],
    *,
    heads: Mapping[str, str],
    readable: set[str],
    targets: Mapping[str, AnchorTarget],
) -> list[AnchorRowIn]:
    """A row for each of `explicit`, resolved on the index of the scope repositories the
    writer reads (`heads`: repo id -> the commit to anchor at). A declaration none of
    them holds is stored refused when the scope names a repository the writer cannot
    read, since it may be there; one in a scope with no repository, or with no indexed
    one, unresolved with the reason."""
    if not explicit:
        return []
    names = _index_names(parsed, explicit)
    indexes = await asyncio.gather(
        *(
            _read_index(
                org, rid, targets[rid].repository.code_namespace, heads[rid], explicit, names
            )
            for rid in parsed.scope.repo_ids
            if rid in heads
        )
    )
    known = {rid: t.repository.code_namespace for rid, t in targets.items()}
    resolver = _Resolver(parsed, explicit, list(indexes), readable, known)
    return [resolver.row(d) for d in explicit]


def _in(r: AnchorRowIn, idx: _Index) -> AnchorRowIn:
    """`r` placed in the repository `idx` read, at the head it read."""
    return {**r, "repo_id": idx.repo_id, "code_namespace": idx.code_namespace, "head": idx.head}


class _Resolver:
    """One declaration's row, by the scope, what the writer reads and the indexes."""

    def __init__(
        self,
        parsed: ParsedDocument,
        explicit: Sequence[Declared],
        indexes: list[_Index],
        readable: set[str],
        known: Mapping[str, str],
    ) -> None:
        self.parsed = parsed
        # each glob's place in the list `_read_index` asked about
        globs = [d.anchor_key for d in explicit if d.glob is not None]
        self.glob_at = {key: i for i, key in enumerate(globs)}
        self.indexes = indexes
        self.readable = readable
        self.unread = _unread(parsed.scope, readable)
        self.known = known  # repo id -> trunk code namespace, for the configured ones
        self.sections = {s.key: s for s in parsed.sections}
        # section key -> the bare names it anchors as symbols, which its file anchors do
        # not track
        self.symbols: dict[str, set[str]] = {}
        for d in parsed.explicit:
            if d.kind == "symbol":
                self.symbols.setdefault(d.section_key, set()).add(bare_name(d.name))

    def base(self, d: Declared) -> AnchorRowIn:
        section = self.sections.get(d.section_key)
        glob = d.glob
        return AnchorRowIn(
            anchor_key=d.anchor_key,
            section_key=d.section_key,
            section_path=list(section.path) if section is not None else [],
            section_sha256=section.text_hash if section is not None else "",
            channel=d.channel,
            declared_in=d.declared_in,
            kind=d.kind,
            declared=d.declared,
            repo_id="",
            code_namespace="",
            path=glob.prefix if glob is not None else (d.path if d.kind == "file" else ""),
            qualified_name=stored_name(glob)
            if glob is not None
            else ("*" if d.kind == "symbol" else ""),
            start_line=0,
            end_line=0,
            state="unresolved",
            reason="",
            resolvable=1,
            tracks=1 if d.kind == "symbol" else 0,
            cited_names=[],
            glob_class=glob.cls if glob is not None else "",
            glob_key=glob.key if glob is not None else "",
            glob_re2=glob.re2 if glob is not None else "",
            glob_rank=glob.rank if glob is not None else 0,
            def_kind="",
            head="",
        )

    def row(self, d: Declared) -> AnchorRowIn:
        r = self.base(d)
        scope = self.parsed.scope
        if not scope.repo_ids:
            if scope.via == "frontmatter":  # a name no repository holds: refused, as unreadable
                return self.refused(r)
            return {**r, "reason": "no_repository_scope"}
        if not self.readable:
            return self.refused(r)
        if not self.indexes:
            first = next(rid for rid in scope.repo_ids if rid in self.readable)
            return {
                **r,
                "reason": "not_indexed",
                "repo_id": first,
                "code_namespace": self.known[first],
            }
        return self.found(d, r)

    def refused(self, r: AnchorRowIn) -> AnchorRowIn:
        """`r` refused, placed in the first configured scope repository the writer cannot
        read, else in none."""
        first = next((rid for rid in self.unread if rid in self.known), "")
        return {
            **r,
            "resolvable": 0,
            "reason": "repository_unknown",
            "repo_id": first,
            "code_namespace": self.known.get(first, ""),
        }

    def matches(self, d: Declared, idx: _Index) -> list[Definition | None]:
        """The targets `d` names in one repository: definitions for a symbol, one entry
        when a file or a glob is there."""
        if d.kind == "file":
            return [None] if d.path in idx.present else []
        if d.glob is not None:
            return [None] if self.glob_at[d.anchor_key] in idx.globs else []
        return self.symbol_targets(d, idx)

    def found(self, d: Declared, r: AnchorRowIn) -> AnchorRowIn:
        hits = [(idx, m) for idx in self.indexes if (m := self.matches(d, idx))]
        if len(hits) > 1:  # in several repositories: none of them is the one
            return {**r, "reason": "ambiguous"}
        if not hits:
            if self.unread:  # it may be in a scope repository the writer cannot read
                return self.refused(r)
            r = _in(r, self.indexes[0])
            return {**r, "reason": "not_found"} if d.kind == "symbol" else {**r, "state": "missing"}
        idx, targets = hits[0]
        if len(targets) > 1:
            return {**_in(r, idx), "reason": "ambiguous"}
        return self.resolved(d, {**_in(r, idx), "state": "fresh"}, idx, targets[0])

    def symbol_targets(self, d: Declared, idx: _Index) -> list[Definition | None]:
        """The distinct definitions `d` names: in its file exactly when it names one
        (`path#Name`, never a tail match), else anywhere."""
        named = {
            (c.path, c.qualified_name): c
            for c in idx.by_name.get(bare_name(d.name), [])
            if names_symbol(d.name, c.qualified_name, c.path) and (not d.path or c.path == d.path)
        }
        return list(named.values())

    def resolved(
        self, d: Declared, r: AnchorRowIn, idx: _Index, target: Definition | None
    ) -> AnchorRowIn:
        if d.kind == "file":
            cited = self.file_cited(d, idx)
            return {**r, "cited_names": cited, "tracks": 1 if cited else 0}
        if target is None:  # a glob that matches a file at the head
            return r
        container = target.kind in CONTAINER_KINDS
        cited = self.cited(d.section_key)
        return {
            **r,
            "path": target.path,
            "qualified_name": target.qualified_name,
            "start_line": target.start_line,
            "end_line": target.end_line,
            "def_kind": "container" if container else "leaf",
            "cited_names": cited if container else [],
        }

    @cached_property
    def _document_cited(self) -> list[str]:
        """Every name the sections cite, gathered once for however many containers the
        document level anchors."""
        return grammar.cited_in(self.parsed.cited, DOCUMENT_KEY)

    def cited(self, section_key: str) -> list[str]:
        """The names a section cites as code, sorted; for the document level, every
        section's."""
        if section_key == DOCUMENT_KEY:
            return list(self._document_cited)
        return grammar.cited_in(self.parsed.cited, section_key)

    def file_cited(self, d: Declared, idx: _Index) -> list[str]:
        """The names d's section cites that its file defines and the section does not
        anchor as symbols; none for a document-level file anchor."""
        if d.section_key == DOCUMENT_KEY:
            return []
        anchored = self.symbols.get(d.section_key, set())
        defined = idx.defined.get(d.path, set())
        cited = (n for n in self.parsed.cited.get(d.section_key, ()) if n not in anchored)
        return sorted(n for n in cited if n in defined)[: grammar.CITED_NAMES_MAX]


def _row_warning(r: AnchorRow, *, multi: bool) -> tuple[grammar.WarningCode, str] | None:
    """The code and detail of the warning one live row draws; None when it draws none."""
    state, reason = r["state"], r["reason"]
    if state == "missing" and not r["anchored_commit"]:
        return "glob_matches_nothing", "repositories" if multi else r["checked_commit"]
    if state != "unresolved" or reason not in ("not_found", "ambiguous"):
        return None
    if reason == "ambiguous" and not r["repo_id"]:  # found in several scope repositories
        symbol = r["kind"] == "symbol"
        return ("symbol_unresolved" if symbol else "glob_matches_nothing"), "ambiguous_repositories"
    if r["qualified_name"] == "*":
        return "symbol_unresolved", f"{reason}@{r['checked_commit']}"
    return None


def _row_warnings(parsed: ParsedDocument, rows: Sequence[AnchorRow]) -> list[AnchorWarning]:
    """The warnings live rows draw: a file or a glob that matched nothing, a symbol with
    no definition or several, and any anchor found in more than one scope repository."""
    multi = len(parsed.scope.repo_ids) > 1
    where = SectionLookup(parsed.sections)
    found: list[AnchorWarning] = []
    for r in rows:
        if drawn := _row_warning(r, multi=multi):
            code, detail = drawn
            channel = cast(grammar.Channel, r["channel"])
            section = where.address(r["section_key"])
            found.append(AnchorWarning(code, r["declared"], channel, section, detail))
    return found


def _unread(scope: RepoScope, readable: Collection[str]) -> list[str]:
    """The scope's repositories the writer does not read, unknown ones included."""
    return [rid for rid in scope.repo_ids if rid not in readable]


def _unknown_references(scope: RepoScope, refused: Sequence[str]) -> list[AnchorWarning]:
    if scope.via == "frontmatter":
        return [AnchorWarning("repository_unknown", scope.ref, detail="frontmatter")]
    if scope.via == "tag":
        return [AnchorWarning("repository_unknown", f"repo:{rid}", detail="tag") for rid in refused]
    return []


def _warnings(
    parsed: ParsedDocument, rows: Sequence[AnchorRow], refused: Sequence[str]
) -> list[AnchorWarning]:
    """The warnings the record stores: the text's, those the final live `rows` draw, and,
    when a row is refused, one `repository_unknown` per reference the writer could not
    resolve, worded alike for an unknown and an unreadable one."""
    unknown = (
        _unknown_references(parsed.scope, refused)
        if any(r["resolvable"] == 0 for r in rows)
        else []
    )
    return _bounded([*parsed.warnings, *_row_warnings(parsed, rows), *unknown])


def _answered(
    parsed: ParsedDocument,
    rows: Sequence[AnchorRow],
    readable: Mapping[str, AnchorTarget],
    resolved: Collection[str] = (),
) -> list[AnchorWarning]:
    """The warnings a writer who does not read every scope repository is answered, worded
    as an unknown repository would draw them. Rows of a repository they cannot read draw
    none. A row in no repository draws its warning only when this write resolved it
    (`resolved`, anchor keys), on the repositories the writer reads: one an earlier
    reader resolved may be ambiguous because of a repository this writer cannot read.
    When the document holds live rows, each reference to a repository the writer does
    not read draws one `repository_unknown`, whether the rows there are refused or kept:
    a mistyped tag beside a good one is told, and an unreadable one reads the same."""
    read = {t.repository.code_namespace for t in readable.values()}
    live = [r for r in rows if r["tombstoned_at"] is None]
    seen = [
        r
        for r in live
        if r["code_namespace"] in read or (not r["code_namespace"] and r["anchor_key"] in resolved)
    ]
    scope = parsed.scope
    unknown = _unknown_references(scope, _unread(scope, readable)) if live else []
    return _bounded([*parsed.warnings, *_row_warnings(parsed, seen), *unknown])


def _bounded(warnings: Sequence[AnchorWarning]) -> list[AnchorWarning]:
    """`warnings` each once, in order, at most WARNINGS_MAX."""
    unique = list(dict.fromkeys(warnings))
    if len(unique) <= grammar.WARNINGS_MAX:
        return unique
    kept = unique[: grammar.WARNINGS_MAX - 1]
    left = len(unique) - len(kept)
    return [*kept, AnchorWarning("limit_exceeded", detail=f"warnings:{left}")]


def _tristate(value: bool | None) -> int:
    return -1 if value is None else int(value)


def record_of(
    row: DocumentRow,
    parsed: ParsedDocument,
    rules: AnchorRules,
    warnings: Sequence[AnchorWarning],
    *,
    writer: str,
    at: datetime,
    rec: ParseRow | None,
) -> ParseRow:
    """The parse record of `row`. A re-parse of the live record's title and text (its
    `content_sha256`) keeps the revision it was first parsed at; after a delete the text
    is parsed anew."""
    fm = parsed.frontmatter
    same_text = document_parses.is_current(
        rec, content_sha256=row.content_sha256, version=row.version
    )
    return ParseRow(
        org=row.org,
        namespace=row.namespace,
        source_uri=row.source_uri,
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        actor=writer,
        doc_version=row.version,
        revision=rec["revision"] if same_text and rec is not None else row.revision,
        content_sha256=row.content_sha256,
        parse_version=grammar.PARSE_VERSION,
        rules_digest=rules.digest(),
        inputs_sha256=grammar.row_inputs(row.tags),
        repo_ids=list(parsed.scope.repo_ids),
        scope_via=parsed.scope.via,
        scope_ref=parsed.scope.ref,
        auto_anchors=0,
        sections=sections_to_record(parsed.sections),
        properties=dict(fm.properties),
        properties_skipped=list(fm.skipped),
        fm_links=list(fm.links),
        fm_auto_anchors=_tristate(fm.auto_anchors),
        fm_check=_tristate(fm.check),
        anchor_warnings=json.dumps([w.as_json() for w in warnings]),
        link_warnings="[]",
        explicit_anchors=len(parsed.explicit),
        parsed_at=at,
        tombstoned_at=None,
        version=version_after(rec["version"] if rec is not None else 0, at),
    )


def housekeeping_close(how: CloseHow, writer: str, at: datetime) -> Close:
    """How a delete or a move (`how`) by `writer` closes the document's open parts."""
    return Close(
        how=how,
        by=writer,
        by_kind=actor_kind(writer),
        channel=write_channel(writer),
        at=at,
    )


async def delete_plan(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    writer: str,
    identity: DocIdentity,
    at: datetime,
    wave: WaveReads | None = None,
    close: Close | None = None,
) -> RevisionPlan:
    """Tombstones of a deleted document's live anchor rows and of its parse record, each
    written by `writer`, the deleter, and its open marks closed `document_deleted` by
    `writer` (`close` when given). A record that holds no anchors costs no anchor or mark
    read, as on the write path. `wave`: as `plan_revision`'s."""
    wave = wave or await WaveReads.read([(org, namespace, source_uri)])
    rec = wave.record(org, namespace, source_uri)
    stored: list[AnchorRow] = []
    open_marks: list[Mark] = []
    if _holds_anchors(rec):
        stored, open_marks = await asyncio.gather(
            _anchor_rows(rec, with_tombstones=False), _open_marks(rec)
        )
    live = rec if rec is not None and rec["tombstoned_at"] is None else None
    gone = tombstones(stored, at, actor=writer)
    marked = plan_marks(
        MarkPlanInput(
            org=org,
            namespace=namespace,
            source_uri=source_uri,
            anchor_plan=AnchorPlan(tuple(gone), (), (), (), frozenset()),
            sections_after=(),
            previous_tokens={},
            open_marks=open_marks,
            anchor_commit={},
            close=close or housekeeping_close("document_deleted", writer, at),
            deleted=True,
        ),
        at=at,
    )
    return RevisionPlan(
        namespace,
        source_uri,
        anchors=gone,
        parse=document_parses.tombstone(live, at, actor=writer) if live is not None else None,
        outcome=AnchorOutcome(),
        marks=_mark_writes(org, identity, marked.changes, actor=writer),
    )


async def write_plans(plans: Sequence[RevisionPlan]) -> None:
    """Insert `plans` under their claims in one write wave: marks, then anchors with the
    write stamps of the repositories they touched, then parse records (a record names the
    revision its anchors were written for, so it lands last)."""
    wave = WavePlan()
    for p in plans:
        wave.marks.extend(p.marks)
        wave.anchors += p.anchors
        wave.parses += [p.parse] if p.parse is not None else []
    wave.touched = {(a["org"], a["code_namespace"]) for a in wave.anchors if a["code_namespace"]}
    await write_wave(wave)


async def _anchor_rows(rec: ParseRow, *, with_tombstones: bool) -> list[AnchorRow]:
    """The anchor rows of `rec`'s document in every repository the record names, and in
    none ('')."""
    org, ns, uri = rec["org"], rec["namespace"], rec["source_uri"]
    cns = _code_namespaces(org, rec["repo_ids"]) | {""}
    with sequential_reads():
        found = await document_anchors.for_documents(
            org, ns, [uri], code_namespaces=sorted(cns), with_tombstones=with_tombstones
        )
    return found.get(uri, [])


async def _held_state(
    org: str, namespace: str, source_uri: str, *, with_tombstones: bool
) -> tuple[ParseRow | None, list[AnchorRow], list[Mark]]:
    """A document's parse record and, when the record holds anchors, its anchor rows and
    open marks, read under its claim: a record without anchors has neither."""
    wave = await WaveReads.read([(org, namespace, source_uri)])
    rec = wave.record(org, namespace, source_uri)
    if not _holds_anchors(rec):
        return rec, [], []
    rows, open_marks = await asyncio.gather(
        _anchor_rows(rec, with_tombstones=with_tombstones), _open_marks(rec)
    )
    return rec, rows, open_marks


def _identity(row: DocumentRow) -> DocIdentity:
    return DocIdentity(row.agent, row.user_id, row.session_id)


def _moved_to(
    row: Any, dst: DocumentRow, actor: str, version: int, **fields: Any
) -> dict[str, Any]:
    return {
        **row,
        "namespace": dst.namespace,
        "source_uri": dst.source_uri,
        "agent": dst.agent,
        "user_id": dst.user_id,
        "session_id": dst.session_id,
        "actor": actor,
        "version": version,
        **fields,
    }


async def carry_code_state(src: DocumentRow, dst: DocumentRow, *, actor: str, at: datetime) -> None:
    """A moved document's code state, carried to where it went (under both claims, after
    the destination's publish and before its effects): its anchor rows with their follow
    state and baselines, each open mark as a new episode there, and its parse record, which
    the destination's parse then reads as its previous one, so nothing re-anchors. The
    source's rows are tombstoned and its open marks close `moved`."""
    org = src.org
    rec, rows, open_marks = await _held_state(
        org, src.namespace, src.source_uri, with_tombstones=False
    )
    if rec is None:
        return
    wave = WavePlan()
    close = housekeeping_close("moved", actor, at)
    holder: dict[str, str] = {}
    for m in open_marks:
        carried = replace(
            carried_open(m, org=org, namespace=dst.namespace, source_uri=dst.source_uri, at=at),
            version=0,
        )
        wave.marks.add(org, _identity(dst), before=None, after=carried, actor=actor)
        if closed := close_parts(m, {p["key"] for p in open_parts(m)}, close):
            wave.marks.add(org, _identity(src), before=m, after=closed, actor=actor)
        holder |= {p["key"]: carried.mark_id for p in open_parts(carried)}
    copies = [
        cast(
            AnchorRow,
            _moved_to(
                r,
                dst,
                actor,
                version_after(r["version"], at),
                mark_id=holder.get(r["anchor_key"], ""),
            ),
        )
        for r in rows
    ]
    wave.anchors = copies + tombstones(rows, at, actor=actor)
    wave.touched = {(org, r["code_namespace"]) for r in copies if r["code_namespace"]}
    if rec["tombstoned_at"] is None:
        wave.parses = [
            cast(
                ParseRow,
                _moved_to(
                    rec, dst, actor, version_after(rec["version"], at), doc_version=dst.version
                ),
            )
        ]
    await write_wave(wave, at=at)


async def revive(doc: DocumentRow, restored: DocumentRow, *, actor: str, at: datetime) -> None:
    """A restored document's code state as its delete left it (under the claim, after the
    restore's publish and before its effects): the anchor rows and the parse record that
    delete tombstoned live again, and the episodes it closed `document_deleted` open again.

    The delete's effects wrote every tombstone and close at one instant, which the parse
    record's tombstone keeps to the millisecond. The document's own tombstone
    (`doc.superseded_at`) is stored to the second and taken before its effects ran, so a
    record tombstoned before it is an older delete's, and nothing is revived. Nor is a
    delete within a day of the tombstone purge: the purge pages each table on its own, so
    it may have taken the anchors and left the record, and a record revived without them
    would read current. The restore's effects parse the text again instead."""
    deleted_at = doc.superseded_at
    if deleted_at is None:
        return
    org, ns, uri = doc.org, doc.namespace, doc.source_uri
    rec, rows, _ = await _held_state(org, ns, uri, with_tombstones=True)
    if rec is None or rec["tombstoned_at"] is None or rec["tombstoned_at"] < deleted_at:
        return
    gone_at = rec["tombstoned_at"]
    if gone_at <= at - _REVIVE_WITHIN:
        return
    gone = [r for r in rows if r["tombstoned_at"] == gone_at]
    episodes: list[Mark] = []
    if gone:  # an episode the delete closed held a part of one of these rows
        with sequential_reads():
            episodes = await document_marks.closed_by_delete(org, ns, uri, gone_at)
    wave = WavePlan(
        anchors=[
            anchor_row(r, version=version_after(r["version"], at), actor=actor, tombstoned_at=None)
            for r in gone
        ],
        parses=[
            cast(
                ParseRow,
                {
                    **rec,
                    "actor": actor,
                    "tombstoned_at": None,
                    "doc_version": restored.version,
                    "version": version_after(rec["version"], at),
                },
            )
        ],
        touched={(org, r["code_namespace"]) for r in gone if r["code_namespace"]},
    )
    for m in episodes:
        wave.marks.add(org, _identity(restored), before=None, after=reopened(m, at=at), actor=actor)
    await write_wave(wave, at=at)


# a day inside the tombstone purge's horizon, so no table's purge has run on a younger
# delete's tombstones whatever this host's clock and ClickHouse's read
_REVIVE_WITHIN = timedelta(days=TOMBSTONE_DAYS - 1)
