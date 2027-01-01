"""`knowledge.list` reads a page of the namespaces' documents by their names, with no key
to find: the page by time (`documents.list_with_chunk_counts`, which a stale list reads
with its open marks' term), a folder's entries (`documents.directory_entries`), a stale
list's repositories (`document_parses.repos_of_namespaces`) and its stale_since page
(`document_marks.stale_page`). Each applies the label condition after the merge, and no
label column is in a sort key, so the rows and bytes it reads grow with a document the
caller is not served: another label set's document in the derived shadow, or one of the
namespace carrying a removal the caller does not hold. Those figures reach the caller in
the `ch` part of `Server-Timing` and in the request's ledger row. So each decides the
request's store figures by the scope it renders and the org before its statement
(`request_work.decided_scope`), whatever it finds. Under the plain filter the org decides:
once parts merge, a namespace's last granule can hold its shadow's first rows, and an org
with no label set and no removal entry keeps its figures. A `mine` list decides before it
reads the stewardship items (`stewardship.attention`). A `repo` list finds its namespaces
in the org's open marks of every namespace, those its caller does not read included
(`marks_read.repo_namespaces`), and a list of deleted documents reads on past the
documents removed for privacy: each holds the figures back on every call. A `repo` list
counts a namespace toward its cap only when it holds a mark in the repository that the
caller's label scope serves (`document_marks.served_mark_namespaces`), judged apart from
the request, under its own name or its derived shadow's, which stands for it.

The statements run on clickhouse-local against the production tables, so each answers the
rows its condition admits, and the client folds the rows and bytes it read into the
request.

A defect these fail on: a list whose answer, statements, `Server-Timing` or ledger row
tell a namespace whose only document is hidden from one that holds no document; a `repo`
list whose figures tell a readable namespace whose only mark in the repository is on a
hidden document from none, whose cap lets such a namespace cut one with a served mark,
that leaves out a namespace whose only served mark sits in its shadow, or whose
judgement notes on the request what the candidates' scopes let in; a list
statement sent before the figures are decided; and a list under the plain filter that
holds its figures back in an org with no labelled row, or keeps them in one that may
hold one.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.code.app.repo_scope import Repository
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import (
    copy_freshness,
    deleted_documents,
    document_reads,
    list_directory,
    marks_read,
    source_access,
)
from server.knowledge.store import documents
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run, summarized

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
# A namespace the caller does not read, and the repository a `repo` list names.
SECRET, REPO = "secret", "r1"
# Namespaces beside NS the caller reads, each with a document it is served.
OTHERS = ("u0", "u1")
REQUESTED_ID = "00000000-0000-0000-0000-0000000000a1"
NOW = datetime(2026, 5, 17, 12, 0, tzinfo=UTC)

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry the removal `other` the reader does not hold, no shadow's set but the
# version of another document its open publication request lets in, and none of these.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
REQUESTS_ONE = LabelScope(
    targets=(NS,),
    requested={SHADOW: (label_scope.RequestedRow(REQUESTED_ID, 3, "b" * 64, NS),)},
    org=ORG,
)
PLAIN = LabelScope(targets=(NS,))
HIDING = {
    "reads a set": READS_A_SET,
    "leaves removed rows out": LEAVES_REMOVED_OUT,
    "requests a version": REQUESTS_ONE,
}

# A stored document: its namespace, address, label set and removal entries.
Doc = tuple[str, str, int, tuple[str, ...]]

# The document each scope leaves out.
HIDDEN: dict[str, Doc] = {
    "reads a set": (SHADOW, "c.md", 2, ()),
    "leaves removed rows out": (NS, "d.md", 0, ("other",)),
    "requests a version": (SHADOW, "c.md", 2, ()),
}
# A document under NS's own name carrying the removal `other`, which a scope leaves out
# once the reader does not hold it (`with_removal_unheld`).
OWN_HIDDEN: Doc = (NS, "e.md", 0, ("other",))


# The statement a `repo` list judges its candidates by (`served_mark_namespaces`).
JUDGING = "SELECT DISTINCT namespace FROM loom.document_open_marks FINAL"


def with_removal_unheld(scope: LabelScope) -> LabelScope:
    """`scope`, with the removal `other` of NS unheld as well."""
    return dataclasses.replace(scope, unheld={NS: ("other",)})


# Each list, by the fields it sends beside `namespace`.
LISTS: dict[str, dict[str, Any]] = {
    "by time": {},
    "stale": {"stale": True},
    "stale since": {"stale": True, "order": "stale_since"},
    "folder": {"delimiter": "/"},
    "mine": {"mine": True},
    "deleted": {"deleted_only": True},
    "repo": {"stale": True, "repo": "acme/widgets"},
}
# The lists that hold their figures back on every call, whatever the scope and the org.
ALWAYS_HELD = {"deleted", "repo"}

TABLES = (
    "documents",
    "chunks",
    "chunk_supersessions",
    "document_parses",
    "document_open_marks",
    "document_marks",
    "document_links",
    "document_drafts",
    "code_index_state",
    "stewardship_events",
)


def _documents(docs: Sequence[Doc]) -> list[str]:
    """`docs` in one part of each table, so in one granule: each document, its parse
    record scoped to REPO, an open mark with a part in REPO and the mark's episode, which
    carries the document's label."""
    if not docs:
        return []
    rows = [
        f"('{ORG}', '{ns}', '{uri}', '{uri}', 'text', 1, 'h-{uri}', {label}, {list(removed)},"
        " toDateTime('2026-05-17 12:00:00', 'UTC'))"
        for ns, uri, label, removed in docs
    ]
    records = [
        f"('{ORG}', '{ns}', '{uri}', 1, 'h-{uri}', ['{REPO}'], 1)" for ns, uri, _l, _r in docs
    ]
    marks = [
        f"('{ORG}', '{ns}', '{uri}', 's', 'code', '00000000-0000-4000-8000-0000000000{n:02d}',"
        f" ['Guide', 's'], ['{REPO}'], 'changed', 0, 0, toDateTime64('2026-03-01 09:00:00', 3),"
        " toDateTime64('2026-03-01 09:00:00', 3), toDateTime64('2026-03-01 09:00:00', 3), 1)"
        for n, (ns, uri, _l, _r) in enumerate(docs, start=1)
    ]
    episodes = [
        f"('{ORG}', '{ns}', '{uri}', 's', 'code', '00000000-0000-4000-8000-0000000000{n:02d}',"
        " 1, 'changed', toDateTime64('2026-03-01 09:00:00', 3),"
        f" toDateTime64('2026-03-01 09:00:00', 3), 1, {label}, 0)"
        for n, (ns, uri, label, _r) in enumerate(docs, start=1)
    ]
    return [
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, reach_removed, ingested_at) VALUES " + ", ".join(rows),
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
        " content_sha256, repo_ids, version) VALUES " + ", ".join(records),
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
        " oldest_alarm_at, changed_at, version) VALUES " + ", ".join(marks),
        "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, open, worst_state, opened_at, changed_at, version, label_set_id, withheld)"
        " VALUES " + ", ".join(episodes),
    ]


class WorldCH:
    """A ClickHouse client over a clickhouse-local database kept under `path`: each
    statement answers the rows its condition admits, and its rows and bytes read are
    folded into the request as the client folds a statement's summary. Each statement,
    its parameters and whether the request held its figures back when it was sent are
    kept."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.sent: list[tuple[str, dict[str, Any], bool]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, dict(params or {}), request_work.store_parts_withheld()))
        rows, summary = summarized([], sql, params, path=self.path)
        request_work.note_ch_summary({**summary, "elapsed_ns": 1_000_000})
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


@pytest.fixture
def world() -> Iterator[Callable[[Sequence[Doc]], Path]]:
    """A database of the tables the lists read, holding the documents given, each made
    apart."""
    with tempfile.TemporaryDirectory(prefix="loom-list-world-") as root:
        made = 0

        def make(docs: Sequence[Doc]) -> Path:
            nonlocal made
            made += 1
            path = Path(root) / str(made)
            setup = ["SET enable_quantized_codec = 1", *(ddl(t) for t in TABLES)]
            run([*setup, *_documents(docs)], "SELECT 1", path=path)
            return path

        yield make


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of NS is the one given, on the targets asked, under
    the ClickHouse memory authority, over a namespace with no mirrored source and no
    withheld copy, at a fixed time. The caller reads NS and OTHERS and no other namespace,
    and REPO is a repository it reads."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *names]

    async def withheld(org: str, namespaces: Any, **_: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def prepare(org: str, namespaces: list[str]) -> source_access.ReadPlan:
        return source_access.ReadPlan(org)

    async def repo(org: str, name: str) -> Repository:
        return Repository(REPO, name, "widgets")

    def reader(org: str) -> Callable[[list[str]], Awaitable[list[str]]]:
        async def readable(page: list[str]) -> list[str]:
            return [ns for ns in page if ns in (NS, *OTHERS)]

        return readable

    for module in (document_reads, list_directory, deleted_documents):
        monkeypatch.setattr(module, "readable_namespaces", named)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(deleted_documents, "utc_now", lambda: NOW)
    monkeypatch.setattr(document_reads, "readable_repo", repo)
    monkeypatch.setattr(marks_read, "_namespace_reader", reader)

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], None]:
    """Install the check of whether an org may hold a labelled row, answering `possible`."""

    def install(possible: bool) -> None:
        async def check(org: str) -> bool:
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)

    return install


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


@dataclasses.dataclass(frozen=True)
class Listed:
    """What a list answered, with what it noted in `degraded`, and reported, and whether
    each statement it sent was sent with the request's figures already held back."""

    answer: dict[str, Any]
    degraded: list[str]
    statements: list[tuple[str, dict[str, Any]]]
    timing: str
    ledger: dict[str, str]
    held: list[bool]


async def _listed(shape: str, path: Path, monkeypatch: pytest.MonkeyPatch) -> Listed:
    """A `shape` list of NS over the database under `path`, as an HTTP request runs it."""
    clear_all()
    client = WorldCH(path)
    monkeypatch.setattr(ch_mod, "_ch", client)
    with _request() as work, degradations.scoped():
        out = await document_reads.handle_knowledge_list(
            KnowledgeListInput(org=ORG, namespace=NS, **LISTS[shape])
        )
        timing = server_timing_header(1, narrowed=False)
        degraded = degradations.current()
    return Listed(
        out.model_dump(),
        degraded,
        [(sql, params) for sql, params, _held in client.sent],
        timing,
        request_work_columns(work),
        [held for _sql, _params, held in client.sent],
    )


@pytest.mark.parametrize("shape", sorted(set(LISTS) - {"repo"}))
@pytest.mark.parametrize("scope", sorted(HIDING))
async def test_a_hidden_document_answers_and_reports_as_no_document(
    shape: str,
    scope: str,
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace whose one document, with its parse record, open mark and episode, the
    scope hides answers as one that holds no document: the same answer, the same
    statements and the same figures, none of which reach the caller, before this
    replica's org check has seen a label. Every statement is sent with the figures
    already held back."""
    scope_of(HIDING[scope])
    org_labels(False)
    empty = await _listed(shape, world([]), monkeypatch)
    hidden = await _listed(shape, world([HIDDEN[scope]]), monkeypatch)
    assert (hidden.answer, hidden.degraded) == (empty.answer, empty.degraded)
    assert hidden.statements == empty.statements
    assert (hidden.timing, hidden.ledger) == (empty.timing, empty.ledger)
    assert hidden.timing == "app;dur=1"
    assert "out_ch_statements" not in hidden.ledger, hidden.ledger
    assert hidden.held and all(hidden.held), hidden.held


@pytest.mark.parametrize("scope", sorted(HIDING))
async def test_a_repo_list_reports_a_hidden_documents_mark_as_no_mark(
    scope: str,
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `repo` list finds its namespaces in the open marks the repository holds in every
    namespace of the org, read with no label condition. In one world no namespace the
    caller reads holds such a mark; in the other NS, which it reads, holds one only on a
    document under its own name the scope leaves out, beside the scope's hidden document,
    whose mark under the shadow's name no caller reads as a namespace. The list judges NS
    by the marks the scope serves before the cap and drops it before any page of its
    documents is read, so the two answer alike. Neither reports the figures of the org's
    marks, those of a namespace the caller does not read included: every statement, the
    first one too, is sent with them held back."""
    scope_of(with_removal_unheld(HIDING[scope]))
    org_labels(False)
    elsewhere: Doc = (SECRET, "s.md", 0, ())
    none = await _listed("repo", world([elsewhere]), monkeypatch)
    hidden = await _listed("repo", world([elsewhere, HIDDEN[scope], OWN_HIDDEN]), monkeypatch)
    assert (hidden.answer, hidden.degraded) == (none.answer, none.degraded)
    assert hidden.answer["rows"] == []
    assert (hidden.timing, hidden.ledger) == (none.timing, none.ledger)
    assert hidden.timing == "app;dur=1"
    assert "out_ch_statements" not in hidden.ledger, hidden.ledger
    for listed in (none, hidden):
        assert listed.held and all(listed.held), listed.held
    judging = [sql for sql, _params in hidden.statements if sql.startswith(JUDGING)]
    assert len(judging) == 1 and len(hidden.statements) == len(none.statements) + 1


async def test_a_repo_list_lists_a_namespace_whose_only_mark_sits_in_its_shadow(
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NS's only mark in the repository is on a document of its derived shadow in the set
    the caller reads, stored under the shadow's name, which the gate refuses as a
    namespace: fails when the shadow's name never stands for NS, so the list leaves out
    a document the caller is served."""
    scope_of(READS_A_SET)
    org_labels(False)
    listed = await _listed("repo", world([(SHADOW, "b.md", 1, ())]), monkeypatch)
    assert [(r["namespace"], r["source_uri"]) for r in listed.answer["rows"]] == [(SHADOW, "b.md")]
    assert listed.degraded == []


@pytest.mark.parametrize(
    "scope", ["reads a set", "requests a version", "plain filter", "leaves removed rows out"]
)
async def test_a_repo_list_reports_a_hidden_shadow_mark_as_no_mark(
    scope: str,
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NS's only mark in the repository is on a document of its shadow in a set the caller
    does not read: whether the scope reads another set of the shadow, lets in another
    version, reads none or leaves the target's removed rows out, the list answers, notes
    and reports as a world with no such mark, with every statement sent after the hold;
    a scope that reads no set of the shadow sends the same statements as that world.
    Fails when the shadow's name lists NS, or counts it toward a cap as many as the
    namespaces with a served mark, which would cut one of them and note the cut, or when
    a scope that reads no set of the shadow judges it."""
    scope_of({**HIDING, "plain filter": PLAIN}[scope])
    org_labels(False)
    monkeypatch.setattr(marks_read, "REPO_NAMESPACES_MAX", len(OTHERS))
    served: list[Doc] = [(ns, "a.md", 0, ()) for ns in OTHERS]
    none = await _listed("repo", world(served), monkeypatch)
    hidden = await _listed("repo", world([*served, (SHADOW, "c.md", 2, ())]), monkeypatch)
    assert (hidden.answer, hidden.degraded) == (none.answer, none.degraded)
    assert {r["namespace"] for r in hidden.answer["rows"]} == set(OTHERS)
    assert hidden.degraded == []
    assert (hidden.timing, hidden.ledger) == (none.timing, none.ledger)
    assert hidden.timing == "app;dur=1"
    for listed in (none, hidden):
        assert listed.held and all(listed.held), listed.held
    if scope != "reads a set":  # a scope that reads no set of the shadow drops it unread
        assert hidden.statements == none.statements


async def test_a_repo_lists_judgement_notes_nothing_on_the_request(
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The label scope a `repo` list builds to judge a candidate notes what it lets in on
    the running read (`request_work.note_admitted`), which the run's record of a reply
    takes as read. A candidate the judgement drops is served nothing, so the judgement
    runs apart from the request (`namespace_labels.judged_apart`) and the request holds
    no note of NS's shadow."""
    scope_of(with_removal_unheld(READS_A_SET))
    org_labels(False)
    plain_load = label_scope._loader
    assert plain_load is not None

    async def noting(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if NS in (targets or ()):
            request_work.note_admitted({SHADOW: (1,)}, {})
        return await plain_load(org, targets)

    monkeypatch.setattr(label_scope, "_loader", noting)
    clear_all()
    monkeypatch.setattr(ch_mod, "_ch", WorldCH(world([OWN_HIDDEN])))
    with _request(), request_work.collect_served() as served:
        out = await document_reads.handle_knowledge_list(
            KnowledgeListInput(org=ORG, namespace=NS, **LISTS["repo"])
        )
    assert out.model_dump()["rows"] == []
    assert served.admitted == {}


async def test_a_repo_lists_cap_counts_no_namespace_whose_marks_are_hidden(
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `repo` list reads at most `REPO_NAMESPACES_MAX` namespaces, cut in name order and
    noted as `repo_namespaces_capped`. A namespace whose only mark in the repository is
    on a document the scope hides takes no place in that count: with as many namespaces
    as the cap holding a mark the caller is served, a hidden one sorted before them cuts
    none of them, notes nothing and answers the same page and cursor as no such
    namespace."""
    scope_of(LEAVES_REMOVED_OUT)
    org_labels(False)
    monkeypatch.setattr(marks_read, "REPO_NAMESPACES_MAX", len(OTHERS))
    served: list[Doc] = [(ns, "a.md", 0, ()) for ns in OTHERS]
    none = await _listed("repo", world(served), monkeypatch)
    hidden = await _listed("repo", world([*served, HIDDEN["leaves removed rows out"]]), monkeypatch)
    assert [(r["namespace"], r["source_uri"]) for r in none.answer["rows"]] == [
        ("u1", "a.md"),
        ("u0", "a.md"),
    ]
    assert (hidden.answer, hidden.degraded) == (none.answer, none.degraded)
    assert none.degraded == []


@pytest.mark.parametrize("shape", sorted(LISTS))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_list_under_the_plain_filter_decides_by_the_org_check(
    shape: str,
    possible: bool,
    world: Callable[[Sequence[Doc]], Path],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the plain filter the list's statement names the target alone, whose last
    granule can hold its shadow's first rows once parts merge: in an org that may hold a
    labelled row the figures are held back before the first statement, and in one that
    holds none they are kept. A list of deleted documents and a `repo` list hold them back
    in either org."""
    scope_of(PLAIN)
    org_labels(possible)
    listed = await _listed(shape, world([]), monkeypatch)
    if possible or shape in ALWAYS_HELD:
        assert listed.timing == "app;dur=1"
        assert "out_ch_statements" not in listed.ledger, listed.ledger
        assert listed.held and all(listed.held), listed.held
    else:
        assert "ch;dur=" in listed.timing, listed.timing
        assert int(listed.ledger["out_ch_statements"]) > 0, listed.ledger
        assert not any(listed.held), listed.held


class _Statements:
    """A client that keeps each statement and its parameters and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return []


# A list read of NS, given the client it reads through.
PAGE_READS: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "list_with_chunk_counts": lambda ch: documents.list_with_chunk_counts(ORG, [NS], ch=ch),
    "directory_entries": lambda ch: documents.directory_entries(
        ORG, [NS], prefix="", limit=51, ch=ch
    ),
}


@pytest.mark.parametrize("read", sorted(PAGE_READS))
@pytest.mark.parametrize("scope", ["reads a set", "leaves removed rows out"])
async def test_a_hidden_document_grows_the_rows_a_list_statement_reads(
    read: str, scope: str, scope_of: Callable[[LabelScope], None]
) -> None:
    """Why the figures are held back: the list's statement, run on clickhouse-local over
    the production table, answers alike with and without a document the scope hides in
    the granule of the documents it serves, and reads more rows with it there. No skip
    index can leave that granule out: it holds a row the list serves."""
    scope_of(HIDING[scope])
    recorded = _Statements()
    await PAGE_READS[read](recorded)
    (sql, params), *_ = recorded.calls
    served: list[Doc] = [(NS, "a.md", 0, ()), (SHADOW, "b.md", 1, ())]
    worlds = {"alone": served, "beside a hidden document": [*served, HIDDEN[scope]]}
    found = {}
    for case, docs in worlds.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("documents"), _documents(docs)[0]]
            found[case] = rows_read(sql, params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = found["alone"], found["beside a hidden document"]
    assert alone == beside != []
    assert n_beside > n_alone, found
