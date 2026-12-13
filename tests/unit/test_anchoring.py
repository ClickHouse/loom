"""`anchoring`: resolving a revision's declarations on the code index, the warnings the
writer is answered, and the fast path that plans nothing. The registry, the code index
and the two stores are in-memory fakes."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.app import memory_links, repo_scope
from server.code.app.repo_scope import AnchorTarget, Repository
from server.code.domain.anchor import Definition
from server.code.domain.anchor_globs import matches_re2
from server.code.domain.index import repo_documents
from server.core.hashing import sha256_document_text
from server.knowledge.app import anchor_views, anchoring
from server.knowledge.domain.anchor_grammar import WARNINGS_MAX, AnchorWarning
from server.knowledge.domain.anchor_rows import AnchorRow
from server.knowledge.domain.marks import Mark
from server.knowledge.domain.sections import SectionLookup, from_record
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import document_anchors, document_marks, document_parses
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.document_parses import ParseRow
from server.knowledge.store.documents import DocumentRow

ORG = "acme"
BILLING = Repository("0123456789", "acme/billing", "acme-billing")
PRIVATE = Repository("abcdef0123", "acme/private", "acme-private")
HEAD = "c" * 40
PRIVATE_HEAD = "d" * 40
PRIVATE_NEXT = "e" * 40
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


_ANON = DocIdentity("-", "-", "-")


class _World:
    """The registry, the code index and the stored rows the fakes answer from."""

    def __init__(self) -> None:
        self.repos = {BILLING.repo_id: BILLING, PRIVATE.repo_id: PRIVATE}
        self.heads = {BILLING.repo_id: HEAD, PRIVATE.repo_id: HEAD}
        self.defs = [
            Definition("src/billing.py", "charge", "charge", start_line=3, end_line=9),
            Definition(
                "src/billing.py", "Invoice", "Invoice", start_line=12, end_line=40, kind="class"
            ),
            Definition("src/billing.py", "Invoice.total", "total", start_line=20, end_line=25),
            Definition("src/refund.py", "refund", "refund", start_line=1, end_line=5),
            Definition("src/a.py", "dup", "dup", start_line=1, end_line=2),
            Definition("src/b.py", "dup", "dup", start_line=1, end_line=2),
        ]
        self.files = {"src/billing.py", "src/refund.py", "src/a.py", "src/b.py"}
        self.indexed = {BILLING.code_namespace}  # the code namespaces holding defs and files
        self.only: dict[str, str] = {}  # path -> the one indexed code namespace holding it
        self.records: dict[str, ParseRow] = {}
        self.rows: list[AnchorRow] = []
        self.marks: list[Mark] = []  # the open marks

    def holds(self, code_namespace: str, path: str) -> bool:
        return (
            code_namespace in self.indexed and self.only.get(path, code_namespace) == code_namespace
        )

    def store(self, plan: anchoring.RevisionPlan) -> None:
        if plan.parse is not None:
            self.records[plan.source_uri] = plan.parse
        for t in plan.marks.transitions:
            self.marks = [m for m in self.marks if m.mark_id != t.after.mark_id]
            self.marks += [t.after] if t.after.open else []
        keys = {r["anchor_key"] for r in plan.anchors}
        self.rows = [r for r in self.rows if r["anchor_key"] not in keys] + plan.anchors


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    def resolve(org: str, ref: str) -> Repository | None:
        return next((r for r in w.repos.values() if ref in (r.name, r.code_namespace)), None)

    async def targets(org: str, ids: Sequence[str]) -> dict[str, AnchorTarget]:
        return {
            rid: AnchorTarget(w.repos[rid], w.heads.get(rid, ""), "", repo_documents.Options())
            for rid in dict.fromkeys(ids)
            if rid in w.repos
        }

    async def candidates(org: str, ns: str, *, names: list[str]) -> list[Definition]:
        return [d for d in w.defs if d.name in names and w.holds(ns, d.path)]

    async def present(org: str, ns: str, paths: Sequence[str]) -> set[str]:
        return {p for p in set(paths) & w.files if w.holds(ns, p)}

    async def glob_hits(org: str, ns: str, globs: Sequence[tuple[str, str]]) -> set[int]:
        return {
            i
            for i, (prefix, re2) in enumerate(globs)
            if any(f.startswith(prefix) and matches_re2(re2, f) and w.holds(ns, f) for f in w.files)
        }

    async def records(org: str, ns: str, uris: Sequence[str]) -> dict[str, ParseRow]:
        return {u: w.records[u] for u in uris if u in w.records}

    async def for_documents(
        org: str,
        ns: str,
        uris: Sequence[str],
        *,
        code_namespaces: Sequence[str],
        with_tombstones: bool = True,
    ) -> dict[str, list[AnchorRow]]:
        found: dict[str, list[AnchorRow]] = {}
        for r in w.rows:
            if r["code_namespace"] in code_namespaces and (
                with_tombstones or r["tombstoned_at"] is None
            ):
                found.setdefault(r["source_uri"], []).append(r)
        return found

    async def open_marks(
        org: str, docs: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], list[Mark]]:
        return {d: [m for m in w.marks if (m.namespace, m.source_uri) == d] for d in docs}

    def trunk(org: str, ns: str) -> str:
        return ns if ns == BILLING.code_namespace else ""

    monkeypatch.setattr(anchoring, "repositories_by_id", lambda org: dict(w.repos))
    monkeypatch.setattr(anchoring, "resolve_repository", resolve)
    monkeypatch.setattr(anchoring, "anchor_targets", targets)
    monkeypatch.setattr(anchoring, "trunk_namespace_of", trunk)
    monkeypatch.setattr(anchoring, "namespace_repo_tag", lambda org, ns: f"repo:{BILLING.repo_id}")
    monkeypatch.setattr(memory_links, "candidates", candidates)
    monkeypatch.setattr(memory_links, "present_paths", present)
    monkeypatch.setattr(memory_links, "glob_hits", glob_hits)
    monkeypatch.setattr(document_parses, "records", records)
    monkeypatch.setattr(document_anchors, "for_documents", for_documents)
    monkeypatch.setattr(document_marks, "open_of_documents", open_marks)
    return w


def _doc(
    text: str,
    *,
    namespace: str = BILLING.code_namespace,
    version: int = 1,
    tags: Sequence[str] = (),
    actor: str = "ada",
) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri="doc://guide.md",
        doc_id="d1",
        content=text,
        **_titled("Guide", text),
        tags=list(tags),
        version=version,
        ingested_at=T0,
        actor=actor,
        revision=version,
    )


def _titled(title: str, text: str) -> dict[str, str]:
    """A row's title and its `content_sha256`, which loom.documents hashes from the title
    and the text."""
    return {"title": title, "content_sha256": sha256_document_text(f"{title}\n{text}")}


def _reads(*namespaces: str) -> anchoring.WriterReads:
    async def reads(code_namespace: str) -> bool:
        return code_namespace in namespaces

    return reads


async def _plan(
    row: DocumentRow,
    *,
    reads: anchoring.WriterReads | None = None,
    prior: DocumentRow | None = None,
    at: datetime = T0,
) -> anchoring.RevisionPlan:
    return await anchoring.plan_revision(
        row,
        writer="ada",
        writer_reads=_reads(BILLING.code_namespace) if reads is None else reads,
        at=at,
        prior=prior,
    )


def _unknown_tag(repo_id: str) -> AnchorWarning:
    return AnchorWarning("repository_unknown", f"repo:{repo_id}", detail="tag")


def _by_declared(plan: anchoring.RevisionPlan) -> dict[str, AnchorRow]:
    return {r["declared"]: r for r in plan.anchors if r["tombstoned_at"] is None}


GUIDE = (
    "# Guide\n\n## Billing\n\n"
    "<!-- loom:covers src/billing.py#charge src/billing.py src/** -->\n\n"
    "Call `charge` and `refund`.\n"
)


async def test_declarations_resolve_on_the_index_at_its_head(world: _World) -> None:
    plan = await _plan(_doc(GUIDE))
    rows = _by_declared(plan)
    symbol = rows["src/billing.py#charge"]
    assert (symbol["state"], symbol["reason"], symbol["resolvable"]) == ("fresh", "", 1)
    assert (symbol["repo_id"], symbol["code_namespace"]) == (BILLING.repo_id, "acme-billing")
    assert (symbol["path"], symbol["qualified_name"], symbol["def_kind"]) == (
        "src/billing.py",
        "charge",
        "leaf",
    )
    assert (symbol["start_line"], symbol["end_line"], symbol["tracks"]) == (3, 9, 1)
    assert (symbol["anchored_commit"], symbol["checked_commit"]) == (HEAD, HEAD)
    file = rows["src/billing.py"]
    assert (file["state"], file["path"], file["qualified_name"]) == ("fresh", "src/billing.py", "")
    # the file defines `charge`, which its section anchors as a symbol; `refund` lives elsewhere
    assert (file["cited_names"], file["tracks"]) == ([], 0)
    glob = rows["src/**"]
    assert (glob["state"], glob["path"], glob["qualified_name"]) == ("fresh", "src/", "#subtree:")
    assert (glob["glob_class"], glob["glob_key"], glob["tracks"]) == ("subtree", "", 0)
    assert plan.outcome.warnings == []
    assert plan.read_index
    assert plan.parse is not None
    assert (plan.parse["repo_ids"], plan.parse["scope_via"]) == ([BILLING.repo_id], "trunk")
    assert plan.parse["explicit_anchors"] == 3


async def test_a_file_anchor_tracks_the_names_its_section_cites_that_it_defines(
    world: _World,
) -> None:
    # `charge` is defined in two files; each file anchor tracks the names of its own file
    world.defs.append(Definition("src/b.py", "charge", "charge", start_line=1, end_line=2))
    text = (
        "# Guide\n\n<!-- loom:covers src/billing.py -->\n\nSee `charge` and `refund`.\n"
        "## Twin\n\n<!-- loom:covers src/b.py -->\n\nSee `charge` and `total`.\n"
    )
    rows = _by_declared(await _plan(_doc(text)))
    assert (rows["src/billing.py"]["cited_names"], rows["src/billing.py"]["tracks"]) == (
        ["charge"],
        1,
    )
    assert (rows["src/b.py"]["cited_names"], rows["src/b.py"]["tracks"]) == (["charge"], 1)


async def test_a_container_symbol_follows_the_names_its_section_cites(world: _World) -> None:
    text = "# Guide\n\n<!-- loom:covers #Invoice -->\n\nSee `total` and `refund`.\n"
    row = _by_declared(await _plan(_doc(text)))["#Invoice"]
    assert (row["qualified_name"], row["def_kind"]) == ("Invoice", "container")
    assert row["cited_names"] == ["refund", "total"]


async def test_a_document_of_many_sections_plans_in_linear_time(world: _World) -> None:
    """Each marker's section, each warning's address and the document's cited names are
    found once: 20,000 sections of one title plan within seconds, where a scan of every
    section per marker or per address takes minutes."""
    sections = "# Step\n<!-- loom:cover src/a.py -->\nSee `total`.\n" * 20_000
    started = time.perf_counter()
    plan = await _plan(_doc(f"---\npaths: ['#Invoice']\n---\n{sections}"))
    assert time.perf_counter() - started < 15
    warnings = plan.outcome.warnings
    assert len(warnings) == WARNINGS_MAX
    assert [(w.detail, w.section) for w in warnings[:2]] == [
        ("unknown_marker", "Step"),
        ("unknown_marker", "Step [2]"),
    ]
    assert _by_declared(plan)["#Invoice"]["cited_names"] == ["total"]


async def test_symbol_unresolved_names_why_and_the_commit_checked(world: _World) -> None:
    text = "# Guide\n\n## Billing\n\n<!-- loom:covers #nowhere_found #dup -->\n"
    plan = await _plan(_doc(text))
    rows = _by_declared(plan)
    assert (rows["#nowhere_found"]["state"], rows["#nowhere_found"]["reason"]) == (
        "unresolved",
        "not_found",
    )
    assert rows["#dup"]["reason"] == "ambiguous"
    assert rows["#dup"]["qualified_name"] == "*"
    assert plan.outcome.warnings == [
        AnchorWarning(
            "symbol_unresolved", "#nowhere_found", "inline", "Billing", f"not_found@{HEAD}"
        ),
        AnchorWarning("symbol_unresolved", "#dup", "inline", "Billing", f"ambiguous@{HEAD}"),
    ]


async def test_a_file_or_glob_that_matches_nothing_warns(world: _World) -> None:
    text = "---\npaths: [src/gone.py]\nglobs: 'lib/**'\n---\n# Guide\n"
    plan = await _plan(_doc(text))
    rows = _by_declared(plan)
    assert rows["src/gone.py"]["state"] == "missing"
    assert rows["lib/**"]["state"] == "missing"
    assert plan.outcome.warnings == [
        AnchorWarning("glob_matches_nothing", "src/gone.py", "frontmatter", "", HEAD),
        AnchorWarning("glob_matches_nothing", "lib/**", "frontmatter", "", HEAD),
    ]


async def test_a_repository_not_yet_indexed_leaves_rows_unresolved(world: _World) -> None:
    world.heads[BILLING.repo_id] = ""
    plan = await _plan(_doc(GUIDE))
    assert {r["reason"] for r in plan.anchors} == {"not_indexed"}
    assert {r["repo_id"] for r in plan.anchors} == {BILLING.repo_id}
    assert not plan.read_index
    assert plan.outcome.warnings == []


async def test_anchors_with_no_repository_scope_are_stored_unresolved(world: _World) -> None:
    plan = await _plan(_doc(GUIDE, namespace="docs"))
    assert {(r["reason"], r["repo_id"], r["resolvable"]) for r in plan.anchors} == {
        ("no_repository_scope", "", 1)
    }
    assert plan.outcome.warnings == [AnchorWarning("no_repository_scope")]


async def test_a_document_with_no_repository_scope_looks_up_no_anchor_target(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unread(org: str) -> dict[str, Repository]:
        raise AssertionError("a repository is looked up for a document with no scope")

    monkeypatch.setattr(anchoring, "anchor_targets", repo_scope.anchor_targets)
    monkeypatch.setattr(anchoring, "repositories_by_id", unread)
    monkeypatch.setattr(repo_scope, "repositories_by_id", unread)
    plan = await _plan(_doc(GUIDE, namespace="docs"))
    assert plan.outcome.warnings == [AnchorWarning("no_repository_scope")]


async def test_unknown_and_unreadable_loom_repo_names_answer_alike(world: _World) -> None:
    """A writer who cannot read a repository learns nothing a name the registry lacks
    would not tell them: the same warnings and the same served anchors."""

    async def answer(ref: str) -> tuple[list[AnchorWarning], list[Any], list[AnchorRow]]:
        text = f"---\nloom-repo: {ref}\npaths: [src/billing.py]\n---\n# Guide\n"
        plan = await _plan(_doc(text, namespace="docs"))
        assert plan.parse is not None
        where = SectionLookup(from_record(plan.parse["sections"]))
        served = anchor_views.served(plan.anchors, where, readable=set())
        return plan.outcome.warnings, [a.model_dump() for a in served], plan.anchors

    world.repos.pop(PRIVATE.repo_id)
    unknown = await answer("acme/private")
    world.repos[PRIVATE.repo_id] = PRIVATE
    unreadable = await answer("acme/private")
    assert (
        unknown[0]
        == unreadable[0]
        == [AnchorWarning("repository_unknown", "acme/private", detail="frontmatter")]
    )
    assert unknown[1] == unreadable[1]
    assert unknown[1][0]["code_details"] is False
    for rows in (unknown[2], unreadable[2]):
        assert [(r["resolvable"], r["reason"], r["state"]) for r in rows] == [
            (0, "repository_unknown", "unresolved")
        ]
    assert unknown[2][0]["repo_id"] == ""


async def test_tagged_repositories_the_writer_cannot_read_warn_per_tag(world: _World) -> None:
    tags = [f"repo:{BILLING.repo_id}", f"repo:{PRIVATE.repo_id}"]
    text = "---\npaths: [src/billing.py]\n---\n# Guide\n"
    plan = await _plan(_doc(text, namespace="docs", tags=tags))
    (row,) = plan.anchors
    assert (row["state"], row["repo_id"]) == ("fresh", BILLING.repo_id)
    assert plan.outcome.warnings == [_unknown_tag(PRIVATE.repo_id)]
    nothing = await _plan(_doc(text, namespace="docs", tags=tags), reads=_reads())
    assert nothing.outcome.warnings == [
        _unknown_tag(BILLING.repo_id),
        _unknown_tag(PRIVATE.repo_id),
    ]


async def test_a_writer_who_cannot_read_the_repository_is_answered_as_for_an_unknown_one(
    world: _World,
) -> None:
    """A reader's record holds warnings that name the repository's commit. A writer who
    cannot read the repository, sending the same text (the record is current) or only a
    new title (the reader's rows are kept), is answered what a repository Loom does not
    know draws, and the record keeps what its rows say."""
    text = "---\npaths: [src/gone.py]\n---\n# Guide\n\n<!-- loom:covers #nowhere_found -->\n"
    unknown_id = "0a1b2c3d4e"
    unknown = await _plan(_doc(text, namespace="docs", tags=[f"repo:{unknown_id}"]), reads=_reads())
    first = _doc(text, namespace="docs", tags=[f"repo:{BILLING.repo_id}"])
    reader = await _plan(first)
    assert [(w.code, w.detail) for w in reader.outcome.warnings] == [
        ("glob_matches_nothing", HEAD),
        ("symbol_unresolved", f"not_found@{HEAD}"),
    ]
    world.store(reader)
    alike = [AnchorWarning("repository_unknown", f"repo:{BILLING.repo_id}", detail="tag")]
    assert unknown.outcome.warnings == [
        AnchorWarning("repository_unknown", f"repo:{unknown_id}", detail="tag")
    ]
    at = T0 + timedelta(minutes=1)
    same = await _plan(first.model_copy(update={"version": 2}), reads=_reads(), prior=first, at=at)
    assert same.parse is None and same.anchors == []
    assert same.outcome.warnings == alike
    retitled = first.model_copy(update={"version": 2, **_titled("Billing guide", text)})
    kept = await _plan(retitled, reads=_reads(), prior=first, at=at)
    assert kept.outcome.warnings == alike
    assert kept.parse is not None
    assert [w["detail"] for w in json.loads(kept.parse["anchor_warnings"])] == [
        HEAD,
        f"not_found@{HEAD}",
    ]
    # a reader sending the same text is answered the record's warnings
    again = await _plan(first.model_copy(update={"version": 2}), prior=first, at=at)
    assert again.outcome == reader.outcome


async def test_a_writer_who_reads_some_scope_repositories_is_answered_only_their_rows(
    world: _World,
) -> None:
    """Rows a reader of both repositories resolved in one the writer cannot read draw no
    warning for the writer; those of the one they read still do, and the tag of the one
    they cannot read draws what an unknown one would."""
    text = "---\npaths: [src/gone.py]\n---\n# Guide\n\n<!-- loom:covers #nowhere_found -->\n"
    first = _doc(
        text, namespace="docs", tags=[f"repo:{BILLING.repo_id}", f"repo:{PRIVATE.repo_id}"]
    )
    both = _reads(BILLING.code_namespace, PRIVATE.code_namespace)
    reader = await _plan(first, reads=both)
    world.store(reader)
    rows = _by_declared(reader)
    assert {r["code_namespace"] for r in rows.values()} == {BILLING.code_namespace}
    assert [w.code for w in reader.outcome.warnings] == [
        "glob_matches_nothing",
        "symbol_unresolved",
    ]
    later = first.model_copy(update={"version": 2})
    at = T0 + timedelta(minutes=1)
    billing = await _plan(later, reads=_reads(BILLING.code_namespace), prior=first, at=at)
    assert billing.outcome.warnings == [
        *reader.outcome.warnings,
        _unknown_tag(PRIVATE.repo_id),
    ]
    private = await _plan(later, reads=_reads(PRIVATE.code_namespace), prior=first, at=at)
    assert private.outcome.warnings == [_unknown_tag(BILLING.repo_id)]


@pytest.mark.parametrize("unknown_tag", [False, True])
async def test_an_anchor_found_in_several_repositories_warns_for_every_kind(
    world: _World, unknown_tag: bool
) -> None:
    """A symbol, a file and a glob that two readable scope repositories both hold track
    nothing, and each says so, also beside a tag no repository answers, which says so
    too. A writer who reads only one of them is never told of the other through the
    reader's rows, only that its tag names no repository they read."""
    world.indexed.add(PRIVATE.code_namespace)
    tags = [f"repo:{BILLING.repo_id}", f"repo:{PRIVATE.repo_id}"]
    unknown = [_unknown_tag("0a1b2c3d4e")] if unknown_tag else []
    if unknown_tag:
        tags.append("repo:0a1b2c3d4e")
    text = "---\npaths: [src/billing.py, src/**]\n---\n# Guide\n\n<!-- loom:covers #charge -->\n"
    first = _doc(text, namespace="docs", tags=tags)
    plan = await _plan(first, reads=_reads(BILLING.code_namespace, PRIVATE.code_namespace))
    rows = _by_declared(plan)
    assert {(r["state"], r["reason"], r["repo_id"]) for r in rows.values()} == {
        ("unresolved", "ambiguous", "")
    }
    assert [(w.code, w.declared, w.detail) for w in plan.outcome.warnings] == [
        ("glob_matches_nothing", "src/billing.py", "ambiguous_repositories"),
        ("glob_matches_nothing", "src/**", "ambiguous_repositories"),
        ("symbol_unresolved", "#charge", "ambiguous_repositories"),
        *[(w.code, w.declared, w.detail) for w in unknown],
    ]
    world.store(plan)
    retitled = first.model_copy(update={"version": 2, **_titled("Billing guide", text)})
    at = T0 + timedelta(minutes=1)
    one = await _plan(retitled, reads=_reads(BILLING.code_namespace), prior=first, at=at)
    assert one.outcome.warnings == [*unknown, _unknown_tag(PRIVATE.repo_id)]  # by repo id


async def test_a_writer_who_reads_some_scope_repositories_keeps_the_rows_of_the_others(
    world: _World,
) -> None:
    """Rows a reader of both repositories resolved in the one the writer cannot read stay
    as they are when the writer changes their section, never re-anchored at the other
    repository's commit nor moved into it. A declaration found in no repository the
    writer reads is refused, as it may be in the other, and the writer is answered what
    a repository Loom does not know draws: a mistyped tag beside a good one says so."""
    world.indexed.add(PRIVATE.code_namespace)
    world.heads[PRIVATE.repo_id] = PRIVATE_HEAD
    world.defs.append(Definition("src/vault.py", "seal", "seal", start_line=1, end_line=4))
    world.files.add("src/vault.py")
    world.only["src/vault.py"] = PRIVATE.code_namespace
    tags = [f"repo:{BILLING.repo_id}", f"repo:{PRIVATE.repo_id}"]
    text = "# Guide\n\n## Vault\n\n<!-- loom:covers src/vault.py#seal src/vault.py -->\n\nSeal.\n"
    first = _doc(text, namespace="docs", tags=tags)
    reader = await _plan(first, reads=_reads(BILLING.code_namespace, PRIVATE.code_namespace))
    world.store(reader)
    resolved = {(r["state"], r["code_namespace"], r["checked_commit"]) for r in reader.anchors}
    assert resolved == {("fresh", PRIVATE.code_namespace, PRIVATE_HEAD)}
    edited = text.replace("Seal.", "Seal twice.") + "<!-- loom:covers #nowhere_found -->\n"
    later = _doc(edited, namespace="docs", tags=tags, version=2)
    at = T0 + timedelta(minutes=1)
    plan = await _plan(later, reads=_reads(BILLING.code_namespace), prior=first, at=at)
    assert [r for r in plan.anchors if r["tombstoned_at"] is not None] == []
    rows = _by_declared(plan)
    for declared in ("src/vault.py#seal", "src/vault.py"):
        kept, theirs = rows[declared], _by_declared(reader)[declared]
        assert {k: v for k, v in kept.items() if k not in ("section_sha256", "version")} == {
            k: v for k, v in theirs.items() if k not in ("section_sha256", "version")
        }
    refused = rows["#nowhere_found"]
    assert (refused["resolvable"], refused["reason"]) == (0, "repository_unknown")
    assert (refused["repo_id"], refused["code_namespace"]) == (
        PRIVATE.repo_id,
        PRIVATE.code_namespace,
    )
    assert plan.outcome.warnings == [_unknown_tag(PRIVATE.repo_id)]
    world.records.clear()
    world.rows.clear()
    unknown_tags = [f"repo:{BILLING.repo_id}", "repo:0a1b2c3d4e"]
    unknown = _doc(edited, namespace="docs", tags=unknown_tags)
    mistyped = await _plan(unknown, reads=_reads(BILLING.code_namespace))
    assert mistyped.outcome.warnings == [_unknown_tag("0a1b2c3d4e")]


@pytest.mark.parametrize(
    ("now_in", "state", "changed_since"),
    [("neither", "missing", PRIVATE_NEXT), ("both", "unresolved", "")],
)
async def test_a_followed_symbol_gone_from_its_repository_takes_that_repositorys_commit(
    world: _World, now_in: str, state: str, changed_since: str
) -> None:
    """A symbol followed in the second scope repository, whose section changes while no
    repository holds it or both do, keeps its place there and that repository's head,
    never the first repository's nor none."""
    world.indexed.add(PRIVATE.code_namespace)
    world.heads[PRIVATE.repo_id] = PRIVATE_HEAD
    seal = Definition("src/vault.py", "seal", "seal", start_line=1, end_line=4)
    world.defs.append(seal)
    world.files.add("src/vault.py")
    world.only["src/vault.py"] = PRIVATE.code_namespace
    both = _reads(BILLING.code_namespace, PRIVATE.code_namespace)
    tags = [f"repo:{BILLING.repo_id}", f"repo:{PRIVATE.repo_id}"]
    text = "# Guide\n\n## Vault\n\n<!-- loom:covers src/vault.py#seal -->\n\nSeal.\n"
    first = _doc(text, namespace="docs", tags=tags)
    world.store(await _plan(first, reads=both))
    if now_in == "neither":
        world.defs.remove(seal)
    else:
        del world.only["src/vault.py"]
    world.heads[PRIVATE.repo_id] = PRIVATE_NEXT
    later = _doc(text.replace("Seal.", "Seal twice."), namespace="docs", tags=tags, version=2)
    plan = await _plan(later, reads=both, prior=first, at=T0 + timedelta(minutes=1))
    (row,) = plan.anchors
    assert (row["repo_id"], row["code_namespace"], row["qualified_name"]) == (
        PRIVATE.repo_id,
        PRIVATE.code_namespace,
        "seal",
    )
    assert (row["state"], row["changed_since"]) == (state, changed_since)
    assert (row["checked_commit"], row["anchored_commit"]) == (PRIVATE_NEXT, PRIVATE_HEAD)


async def test_every_row_a_write_plans_carries_the_writers_actor(world: _World) -> None:
    """A write that keeps the document's author (a metadata edit, a restore) records its
    anchors and its parse in the name of whoever wrote."""
    plan = await _plan(_doc(GUIDE, actor="bob"))
    assert plan.parse is not None
    assert {r["actor"] for r in plan.anchors} | {plan.parse["actor"]} == {"ada"}


def test_only_a_repository_document_names_the_commit_its_close_records() -> None:
    """The mirror writes the commit that last changed the file into its metadata; a
    person who writes the same keys names no commit and no author."""
    from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR

    meta = json.dumps({"repo_commit_changed": "c" * 40, "repo_commit_author": "eve"})
    person = _doc("# Guide\n").model_copy(update={"metadata": meta})
    mirrored = person.model_copy(update={"actor": REPO_DOCUMENTS_ACTOR})
    closes = [anchoring.close_of(row, row.actor, T0) for row in (person, mirrored)]
    assert [(c.commit, c.commit_author) for c in closes] == [("", ""), ("c" * 40, "eve")]


async def test_a_document_without_anchors_reads_no_stored_rows(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its record says it holds none and its text declares none, and neither its write nor
    its delete reads its rows or its open marks; once the text declares one, the stored
    rows are read, since a tombstone may hold the key, and no open mark, which only a
    record holding anchors can have."""
    reads: list[Sequence[str]] = []
    mark_reads: list[Sequence[tuple[str, str]]] = []
    for_documents = document_anchors.for_documents
    open_of_documents = document_marks.open_of_documents

    async def counted(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        reads.append(uris)
        return await for_documents(org, ns, uris, **kw)

    async def marks_counted(org: str, docs: Sequence[tuple[str, str]]) -> Any:
        mark_reads.append(docs)
        return await open_of_documents(org, docs)

    monkeypatch.setattr(document_anchors, "for_documents", counted)
    monkeypatch.setattr(document_marks, "open_of_documents", marks_counted)
    first = _doc("# Guide\n\nPlain.\n")
    world.store(await _plan(first))
    plain = _doc("# Guide\n\nStill plain.\n", version=2)
    plan = await _plan(plain, prior=first, at=T0 + timedelta(minutes=1))
    assert plan.parse is not None and plan.anchors == []
    world.store(plan)
    at = T0 + timedelta(minutes=2)
    gone = await anchoring.delete_plan(
        ORG, plain.namespace, plain.source_uri, writer="ada", identity=_ANON, at=at
    )
    assert gone.anchors == [] and gone.parse is not None
    assert reads == [] and mark_reads == []
    anchored = _doc("# Guide\n\n<!-- loom:covers src/billing.py -->\n", version=3)
    plan = await _plan(anchored, prior=plain, at=at)
    assert len(reads) == 1 and len(plan.anchors) == 1 and mark_reads == []


async def test_only_a_large_frontmatter_is_read_off_the_event_loop(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The YAML loader is pure Python: past a couple of KiB a frontmatter holds the loop
    longer than the largest parse kept on it."""
    threaded: list[str] = []
    to_thread = asyncio.to_thread

    async def recorded(fn: Callable[..., Any], /, *args: Any) -> Any:
        threaded.append(fn.__name__)
        return await to_thread(fn, *args)

    monkeypatch.setattr(asyncio, "to_thread", recorded)
    await _plan(_doc("---\ntitle: Guide\n---\n# Guide\n"))
    assert threaded == []
    keys = "\n".join(f"k{i}: {'v' * 40}" for i in range(60))
    plan = await _plan(_doc(f"---\n{keys}\n---\n# Guide\n", version=2))
    assert threaded == ["read_frontmatter"]
    assert plan.parse is not None and plan.parse["properties"]["k0"] == "v" * 40


async def test_warnings_are_bounded(world: _World) -> None:
    many = ", ".join(f"'!x{i}'" for i in range(WARNINGS_MAX + 20))
    plan = await _plan(_doc(f"---\npaths: [{many}]\n---\n# Guide\n"))
    warnings = plan.outcome.warnings
    assert len(warnings) == WARNINGS_MAX
    assert warnings[-1] == AnchorWarning("limit_exceeded", detail="warnings:21")


async def test_a_metadata_write_in_an_unchanged_scope_plans_nothing(world: _World) -> None:
    first = _doc(GUIDE)
    plan = await _plan(first)
    world.store(plan)
    retitled_tags = first.model_copy(update={"version": 2, "tags": ["team:billing"]})
    again = await _plan(retitled_tags, prior=first, at=T0 + timedelta(minutes=1))
    assert again.parse is None and again.anchors == []
    assert again.outcome == plan.outcome
    assert not again.read_index


async def test_the_record_of_the_title_and_text_written_is_current_whatever_came_before(
    world: _World,
) -> None:
    """The record's `content_sha256` covers the title: writing back the title and text it
    was parsed from plans nothing, also over a retitled version whose parse never ran."""
    first = _doc(GUIDE)
    world.store(await _plan(first))
    retitled = first.model_copy(update={"version": 2, **_titled("Billing guide", GUIDE)})
    back = first.model_copy(update={"version": 3})
    again = await _plan(back, prior=retitled, at=T0 + timedelta(minutes=1))
    assert again.parse is None and again.anchors == []


@pytest.mark.parametrize(
    "change",
    ["title", "repo_tag", "indexed_now", "parse_version"],
)
async def test_the_fast_path_parses_again_when_an_input_changed(
    world: _World, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "---\npaths: [src/billing.py]\n---\n# Guide\n"
    if change == "indexed_now":
        world.heads[BILLING.repo_id] = ""
    first = _doc(text)
    world.store(await _plan(first))
    update: dict[str, Any] = {"version": 2}
    if change == "title":
        update |= _titled("Billing guide", text)
    if change == "repo_tag":
        update["tags"] = [f"repo:{PRIVATE.repo_id}"]
    if change == "indexed_now":
        world.heads[BILLING.repo_id] = HEAD
    if change == "parse_version":
        monkeypatch.setattr(anchoring.grammar, "PARSE_VERSION", 2)
    again = await _plan(first.model_copy(update=update), prior=first, at=T0 + timedelta(minutes=1))
    assert again.parse is not None


async def test_a_same_text_write_after_the_first_index_resolves_what_waited(
    world: _World,
) -> None:
    """A scope repository's first index changes the rules, so the next write, of the same
    text too, resolves the anchors stored `not_indexed` at its head; the one after is on
    the fast path again."""
    world.heads[BILLING.repo_id] = ""
    first = _doc("---\npaths: [src/billing.py]\n---\n# Guide\n")
    waiting = await _plan(first)
    (row,) = waiting.anchors
    assert (row["reason"], row["anchored_commit"]) == ("not_indexed", "")
    world.store(waiting)
    world.heads[BILLING.repo_id] = HEAD
    second = first.model_copy(update={"version": 2})
    again = await _plan(second, prior=first, at=T0 + timedelta(minutes=1))
    (row,) = again.anchors
    assert (row["state"], row["reason"], row["anchored_commit"]) == ("fresh", "", HEAD)
    world.store(again)
    third = first.model_copy(update={"version": 3})
    assert (await _plan(third, prior=second, at=T0 + timedelta(minutes=2))).parse is None


async def test_a_refused_repository_the_writer_reads_now_parses_again(world: _World) -> None:
    text = "---\nloom-repo: acme/billing\npaths: [src/billing.py]\n---\n# Guide\n"
    first = _doc(text, namespace="docs")
    refused = await _plan(first, reads=_reads())
    assert [w.code for w in refused.outcome.warnings] == ["repository_unknown"]
    world.store(refused)
    later = first.model_copy(update={"version": 2})
    again = await _plan(later, prior=first, at=T0 + timedelta(minutes=1))
    assert again.parse is not None
    (row,) = [r for r in again.anchors if r["tombstoned_at"] is None]
    assert (row["state"], row["resolvable"], row["repo_id"]) == ("fresh", 1, BILLING.repo_id)


async def test_a_re_parse_of_the_same_text_keeps_its_revision(world: _World) -> None:
    first = _doc("# Guide\n")
    world.store(await _plan(first))
    tagged = first.model_copy(
        update={"version": 5, "revision": 5, "tags": [f"repo:{PRIVATE.repo_id}"]}
    )
    again = await _plan(tagged, prior=first, at=T0 + timedelta(minutes=1))
    assert again.parse is not None
    assert (again.parse["revision"], again.parse["doc_version"]) == (1, 5)


async def test_the_same_text_written_after_a_delete_takes_its_new_revision(
    world: _World,
) -> None:
    first = _doc("# Guide\n")
    world.store(await _plan(first))
    at = T0 + timedelta(minutes=1)
    world.store(
        await anchoring.delete_plan(
            ORG, first.namespace, first.source_uri, writer="ada", identity=_ANON, at=at
        )
    )
    back = first.model_copy(update={"version": 3, "revision": 3})
    again = await _plan(back, prior=first, at=at + timedelta(minutes=1))
    assert again.parse is not None
    assert (again.parse["revision"], again.parse["tombstoned_at"]) == (3, None)


async def test_a_write_without_a_principal_reads_its_trunk_and_a_sync_copy_its_tags(
    world: _World,
) -> None:
    trunk_row = _doc("# G\n")
    reads = anchoring.worker_reads(
        ORG, BILLING.code_namespace, trunk_row, anchoring.RepoScope((), "trunk")
    )
    assert await reads(BILLING.code_namespace)
    assert not await reads(PRIVATE.code_namespace)
    synced = _doc("# G\n", namespace="docs", actor=SYNC_WORKER_ACTOR)
    tag_scope = anchoring.RepoScope((PRIVATE.repo_id,), "tag")
    assert await anchoring.worker_reads(ORG, "docs", synced, tag_scope)(PRIVATE.code_namespace)
    by_person = _doc("# G\n", namespace="docs")
    assert not await anchoring.worker_reads(ORG, "docs", by_person, tag_scope)(
        PRIVATE.code_namespace
    )


async def test_a_waves_plans_read_records_once_a_namespace_and_targets_once_a_scope(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a plan of a wave reads its own parse record, or reads the anchor targets
    of a repository scope another plan of the wave read (concurrently or before)."""
    record_reads: list[tuple[str, list[str]]] = []
    target_reads: list[tuple[str, ...]] = []
    records, targets = document_parses.records, anchoring.anchor_targets

    async def read_records(org: str, ns: str, uris: Sequence[str]) -> dict[str, ParseRow]:
        record_reads.append((ns, sorted(uris)))
        return await records(org, ns, uris)

    async def read_targets(org: str, ids: Sequence[str]) -> dict[str, AnchorTarget]:
        target_reads.append(tuple(ids))
        await asyncio.sleep(0)  # the wave's other plans ask meanwhile
        return await targets(org, ids)

    monkeypatch.setattr(document_parses, "records", read_records)
    monkeypatch.setattr(anchoring, "anchor_targets", read_targets)
    billing = [_doc(GUIDE).model_copy(update={"source_uri": f"doc://g{i}.md"}) for i in range(5)]
    docs = [*billing, _doc(GUIDE, namespace="docs")]
    wave = await anchoring.WaveReads.read((d.org, d.namespace, d.source_uri) for d in docs)
    plans = await asyncio.gather(
        *(
            anchoring.plan_revision(
                d, writer="ada", writer_reads=_reads(BILLING.code_namespace), at=T0, wave=wave
            )
            for d in docs
        )
    )
    assert sorted(record_reads) == [
        (BILLING.code_namespace, sorted(d.source_uri for d in billing)),
        ("docs", ["doc://guide.md"]),
    ]
    assert sorted(target_reads) == [(), (BILLING.repo_id,)]
    assert {r["repo_id"] for p in plans[:5] for r in p.anchors} == {BILLING.repo_id}


async def test_a_delete_tombstones_the_live_rows_and_the_record_as_the_deleter(
    world: _World,
) -> None:
    world.store(await _plan(_doc(GUIDE)))
    at = T0 + timedelta(minutes=1)
    uri = "doc://guide.md"
    plan = await anchoring.delete_plan(
        ORG, BILLING.code_namespace, uri, writer="bob", identity=_ANON, at=at
    )
    assert len(plan.anchors) == 3
    assert {(r["tombstoned_at"], r["actor"]) for r in plan.anchors} == {(at, "bob")}
    assert plan.parse is not None
    assert (plan.parse["tombstoned_at"], plan.parse["actor"]) == (at, "bob")
    world.store(plan)
    again = await anchoring.delete_plan(
        ORG, BILLING.code_namespace, uri, writer="bob", identity=_ANON, at=at
    )
    assert again.anchors == [] and again.parse is None
