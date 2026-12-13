"""Parse a published revision and record its sections and anchors.

`plan_revision` runs under the document's claim, after the publish, and inserts nothing:
it reads the previous parse record and the stored anchor rows, parses the text, resolves
the declarations that need it on the code index of the repositories the writer reads,
and merges the result (`anchor_plan.plan`). `write_plans` inserts a wave's plans, one
insert per table, anchors before parse records: the record is the next write's previous
revision, so it lands last. A metadata-only write in an unchanged scope plans nothing.

Resolution reads only repositories the writer reads. A declaration in one the writer
cannot read is stored refused (`resolvable = 0`), and the writer's warnings are those of
an unknown repository.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import Any, cast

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
from server.code.domain.definitions import CONTAINER_KINDS
from server.code.domain.index.remote import repo_id_of
from server.core.ch import sequential_reads
from server.knowledge.domain import anchor_grammar as grammar
from server.knowledge.domain.anchor_grammar import (
    AnchorRules,
    AnchorWarning,
    Declared,
    ParsedDocument,
    RepoScope,
)
from server.knowledge.domain.anchor_plan import AnchorRowIn, PlanInput, Wanted, plan, to_resolve
from server.knowledge.domain.anchor_rows import AnchorRow, tombstones, version_after
from server.knowledge.domain.frontmatter import Frontmatter, read_frontmatter
from server.knowledge.domain.sections import DOCUMENT_KEY, SectionLookup, from_record
from server.knowledge.domain.sections import to_record as sections_to_record
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR, SYNC_WORKER_ACTOR
from server.knowledge.store import document_anchors, document_parses
from server.knowledge.store.document_parses import ParseRow
from server.knowledge.store.documents import DocumentRow

# not a setting: above this many characters a parse runs off the event loop
_PARSE_IN_THREAD_CHARS = 16_384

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
        scope = grammar.repository_scope(
            trunk_repo=self.trunk_repo,
            tags=row.tags,
            frontmatter_repo=fm.repo,
            frontmatter_repo_id=self.frontmatter_repo_id,
        )
        return RepoScope(scope.repo_ids[: grammar.SCOPE_REPOS_MAX], scope.via, scope.ref)


def _rules(targets: Mapping[str, AnchorTarget]) -> AnchorRules:
    return AnchorRules(frozenset(rid for rid, t in targets.items() if t.head))


def decode_warnings(text: str) -> list[AnchorWarning]:
    """The warnings a parse record stores."""
    return [AnchorWarning(**w) for w in json.loads(text or "[]")]


async def _unknown_now_readable(org: str, rec: ParseRow, writer_reads: WriterReads) -> bool:
    """Whether a repository a stored `repository_unknown` warning names is one the writer
    reads now: the record then holds refused rows this writer can resolve."""
    refs = [
        w.declared
        for w in decode_warnings(rec["anchor_warnings"])
        if w.code == "repository_unknown"
    ]
    if not refs:
        return False
    by_id = repositories_by_id(org)
    for ref in refs:
        repo = by_id.get(frontmatter_repo_id(org, ref) if ref else "")
        if repo is not None and await writer_reads(repo.code_namespace):
            return True
    return False


async def _fast_path(
    org: str,
    row: DocumentRow,
    rec: ParseRow | None,
    *,
    prior: DocumentRow | None,
    scope: RepoScope,
    rules: AnchorRules,
    writer_reads: WriterReads,
) -> bool:
    """Whether the stored record already says everything this revision would: the same
    text and title, parse version, inputs, rules and scope, and no refused repository
    the writer now reads."""
    if rec is None or not document_parses.is_current(
        rec, content_sha256=row.content_sha256, version=row.version
    ):
        return False
    same = (
        (prior is None or prior.title == row.title)
        and rec["parse_version"] >= grammar.PARSE_VERSION
        and rec["inputs_sha256"] == grammar.row_inputs(row.tags)
        and rec["rules_digest"] == rules.digest()
        and list(scope.repo_ids) == list(rec["repo_ids"])
    )
    return same and not await _unknown_now_readable(org, rec, writer_reads)


async def plan_revision(
    row: DocumentRow,
    *,
    writer: str,
    writer_reads: WriterReads | None,
    at: datetime,
    prior: DocumentRow | None = None,
) -> RevisionPlan:
    """What anchoring `row` (just published, under its claim) inserts. Reads only.
    `writer_reads` says whether the writer reads a code namespace; None for a write no
    principal makes, which reads what `worker_reads` allows."""
    org, ns, uri = row.org, row.namespace, row.source_uri
    with sequential_reads():
        rec = (await document_parses.records(org, ns, [uri])).get(uri)
    fm = read_frontmatter(row.content)
    inputs = _ScopeInputs.of(org, ns, fm)
    scope = inputs.scope(row, fm)
    reads = writer_reads or worker_reads(org, ns, row, scope)
    targets = await anchor_targets(org, scope.repo_ids)
    rules = _rules(targets)
    if await _fast_path(org, row, rec, prior=prior, scope=scope, rules=rules, writer_reads=reads):
        assert rec is not None  # the fast path holds only for a current record
        outcome = AnchorOutcome(
            decode_warnings(rec["anchor_warnings"]), list(rec["properties_skipped"])
        )
        return RevisionPlan(ns, uri, anchors=[], parse=None, outcome=outcome)
    parsed, stored = await asyncio.gather(
        _parse(row, fm, inputs, rec, prior), _stored(org, row, rec, scope)
    )
    return await _plan_parsed(
        row,
        parsed,
        stored,
        rec,
        targets,
        rules,
        writer=writer,
        writer_reads=reads,
        at=at,
        prior=prior,
    )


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


async def _stored(
    org: str, row: DocumentRow, rec: ParseRow | None, scope: RepoScope
) -> list[AnchorRow]:
    """The document's stored rows, tombstones included, in every repository its previous
    record or its scope now names, and in none ('')."""
    ids = [*scope.repo_ids, *(rec["repo_ids"] if rec is not None else [])]
    cns = _code_namespaces(org, ids) | {""}
    with sequential_reads():
        found = await document_anchors.for_documents(
            org, row.namespace, [row.source_uri], code_namespaces=sorted(cns)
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
    stored: list[AnchorRow],
    rec: ParseRow | None,
    targets: Mapping[str, AnchorTarget],
    rules: AnchorRules,
    *,
    writer: str,
    writer_reads: WriterReads,
    at: datetime,
    prior: DocumentRow | None,
) -> RevisionPlan:
    readable = await _readable(targets, writer_reads)
    heads = {
        rid: _Head(t.repository.code_namespace, t.tip or t.head)
        for rid, t in readable.items()
        if t.head
    }
    refused = [rid for rid in parsed.scope.repo_ids if rid not in readable]
    inp = _plan_input(row, parsed, stored, rec, _anchor_commit(row, heads))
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
    warnings = _warnings(parsed, merged.live, refused)
    return RevisionPlan(
        row.namespace,
        row.source_uri,
        anchors=list(merged.rows),
        parse=record_of(row, parsed, rules, warnings, writer=writer, at=at, rec=rec, prior=prior),
        outcome=AnchorOutcome(warnings, list(parsed.frontmatter.skipped)),
        anchor_commit=inp.anchor_commit,
        read_index=bool(explicit and heads),
    )


def _plan_input(
    row: DocumentRow,
    parsed: ParsedDocument,
    stored: list[AnchorRow],
    rec: ParseRow | None,
    anchor_commit: Mapping[str, str],
) -> PlanInput:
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
            "actor": row.actor,
        },
        sections=parsed.sections,
        previous_hashes={s.key: s.text_hash for s in previous},
        previous_scope=tuple(live_rec["repo_ids"]) if live_rec is not None else None,
        scope=parsed.scope.repo_ids,
        text_changed=not document_parses.is_current(
            live_rec, content_sha256=row.content_sha256, version=row.version
        ),
        wanted=[
            Wanted(d.anchor_key, d.section_key, d.channel, d.kind, d.declared)
            for d in parsed.explicit
        ],
        stored=stored,
        anchor_commit=anchor_commit,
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
        memory_links.candidates(org, code_namespace, names=list(names)) if names else _none(),
        memory_links.present_paths(org, code_namespace, files) if files else _nothing(),
        memory_links.glob_hits(org, code_namespace, globs) if globs else _no_hits(),
    )
    by_name: dict[str, list[Definition]] = {}
    defined: dict[str, set[str]] = {}
    for c in found:
        name = c.name or bare_name(c.qualified_name)
        by_name.setdefault(name, []).append(c)
        defined.setdefault(c.path, set()).add(name)
    return _Index(repo_id, code_namespace, head, by_name, defined, present, hits)


async def _none() -> list[Definition]:
    return []


async def _nothing() -> set[str]:
    return set()


async def _no_hits() -> set[int]:
    return set()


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
    writer reads (`heads`: repo id -> the commit to anchor at). A declaration in a
    repository the writer cannot read is stored refused; one in a scope with no
    repository, or with no indexed one, unresolved with the reason."""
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
                return {**r, "resolvable": 0, "reason": "repository_unknown"}
            return {**r, "reason": "no_repository_scope"}
        if not self.readable:
            first = next((rid for rid in scope.repo_ids if rid in self.known), "")
            return {
                **r,
                "resolvable": 0,
                "reason": "repository_unknown",
                "repo_id": first,
                "code_namespace": self.known.get(first, ""),
            }
        if not self.indexes:
            first = next(rid for rid in scope.repo_ids if rid in self.readable)
            return {
                **r,
                "reason": "not_indexed",
                "repo_id": first,
                "code_namespace": self.known[first],
            }
        return self.found(d, r)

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
        names = {n for names in self.parsed.cited.values() for n in names}
        return sorted(names)[: grammar.CITED_NAMES_MAX]

    def cited(self, section_key: str) -> list[str]:
        """The names a section cites as code, sorted; for the document level, every
        section's."""
        if section_key == DOCUMENT_KEY:
            return list(self._document_cited)
        return sorted(set(self.parsed.cited.get(section_key, ())))[: grammar.CITED_NAMES_MAX]

    def file_cited(self, d: Declared, idx: _Index) -> list[str]:
        """The names d's section cites that its file defines and the section does not
        anchor as symbols; none for a document-level file anchor."""
        if d.section_key == DOCUMENT_KEY:
            return []
        anchored = self.symbols.get(d.section_key, set())
        defined = idx.defined.get(d.path, set())
        cited = (n for n in self.parsed.cited.get(d.section_key, ()) if n not in anchored)
        return sorted(n for n in cited if n in defined)[: grammar.CITED_NAMES_MAX]


def _row_warnings(
    parsed: ParsedDocument, rows: Sequence[AnchorRow], refused: Sequence[str]
) -> list[AnchorWarning]:
    """The warnings the final live rows draw: a file or a glob that matched nothing, a
    symbol with no definition or several, and one `repository_unknown` per reference
    the writer cannot resolve, worded alike for an unknown and an unreadable one."""
    multi = len(parsed.scope.repo_ids) > 1
    where = SectionLookup(parsed.sections)
    found: list[AnchorWarning] = []
    for r in rows:
        section = where.address(r["section_key"])
        channel = cast(grammar.Channel, r["channel"])
        if r["state"] == "missing" and not r["anchored_commit"]:
            detail = "repositories" if multi else r["checked_commit"]
            found.append(
                AnchorWarning("glob_matches_nothing", r["declared"], channel, section, detail)
            )
        elif (
            r["state"] == "unresolved"
            and r["qualified_name"] == "*"
            and r["reason"]
            in (
                "not_found",
                "ambiguous",
            )
        ):
            if r["reason"] == "ambiguous" and not r["repo_id"]:
                detail = "ambiguous_repositories"
            else:
                detail = f"{r['reason']}@{r['checked_commit']}"
            found.append(
                AnchorWarning("symbol_unresolved", r["declared"], channel, section, detail)
            )
    if any(r["resolvable"] == 0 for r in rows):
        found.extend(_unknown_references(parsed.scope, refused))
    return found


def _unknown_references(scope: RepoScope, refused: Sequence[str]) -> list[AnchorWarning]:
    if scope.via == "frontmatter":
        return [AnchorWarning("repository_unknown", scope.ref, detail="frontmatter")]
    if scope.via == "tag":
        return [AnchorWarning("repository_unknown", f"repo:{rid}", detail="tag") for rid in refused]
    return []


def _warnings(
    parsed: ParsedDocument, rows: Sequence[AnchorRow], refused: Sequence[str]
) -> list[AnchorWarning]:
    """The text warnings, then the row warnings, each once, at most WARNINGS_MAX."""
    unique = list(dict.fromkeys([*parsed.warnings, *_row_warnings(parsed, rows, refused)]))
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
    prior: DocumentRow | None,
) -> ParseRow:
    """The parse record of `row`. A re-parse of the live record's text and title keeps
    the revision it was first parsed at; after a delete the text is parsed anew."""
    fm = parsed.frontmatter
    same_text = document_parses.is_current(
        rec, content_sha256=row.content_sha256, version=row.version
    ) and (prior is None or prior.title == row.title)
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


async def delete_plan(org: str, namespace: str, source_uri: str, *, at: datetime) -> RevisionPlan:
    """Tombstones of a deleted document's live anchor rows and of its parse record."""
    with sequential_reads():
        rec = (await document_parses.records(org, namespace, [source_uri])).get(source_uri)
        cns = _code_namespaces(org, rec["repo_ids"] if rec is not None else []) | {""}
        stored = await document_anchors.for_documents(
            org, namespace, [source_uri], code_namespaces=sorted(cns), with_tombstones=False
        )
    live = rec is not None and rec["tombstoned_at"] is None
    return RevisionPlan(
        namespace,
        source_uri,
        anchors=tombstones(stored.get(source_uri, []), at),
        parse=document_parses.tombstone(rec, at) if live and rec is not None else None,
        outcome=AnchorOutcome(),
    )


async def write_plans(plans: Sequence[RevisionPlan]) -> None:
    """Insert `plans` under their claims: one insert per table, anchors before parse
    records (a record names the revision its anchors were written for); a table with no
    row gets no statement."""
    await document_anchors.insert([a for p in plans for a in p.anchors])
    await document_parses.insert([p.parse for p in plans if p.parse is not None])
