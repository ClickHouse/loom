"""A labelled document is stored in its target's derived shadow, and so are its parse
record, its open marks and its chunks' retirements. A list filter that reads those side
rows (`property_equals`, `stale`, the stale_since page, `protected`, a `repo` list's
namespaces) keeps each document the caller's label scope admits under either name, as the
list by time serves it, and none it hides; a list row under a protected prefix of its
target says so; a page read at its addresses serves no row the scope hides; and an
upsert's duplicate chunk count counts the chunks the caller reads and no other. The
statements run on clickhouse-local against the real tables, under a loader that answers
as the real one does: a scope of a target reads its shadow's readable set, and a scope
that names a shadow as its target reads it plain."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeListInput
from server.knowledge.app import (
    copy_freshness,
    document_reads,
    document_rules,
    list_living,
    source_access,
)
from server.knowledge.domain.document_review import NO_RULES
from server.knowledge.domain.review_rules import review_rules_of
from server.knowledge.domain.text_owner import TextOwner
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import document_marks
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentListRow, DocumentRow
from server.memory.api.models_stewardship import StewardshipItem
from server.memory.app import stewardship
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
READ, HIDDEN = 7, 9  # the shadow's label set the caller reads, and one it does not
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold
MODEL = "m"
DANA = "human:dana"  # the caller, steward of the items
AT = datetime(2026, 5, 17, 12, 0, 0)

# (namespace, source_uri, label set, removal entries): one served document under each name,
# and one the scope hides under each.
DOCS: list[tuple[str, str, int, tuple[str, ...]]] = [
    (NS, "a.md", 0, ()),
    (SHADOW, "b.md", READ, ()),
    (SHADOW, "c.md", HIDDEN, ()),
    (NS, "d.md", 0, (REMOVAL,)),
]
SERVED = {(NS, "a.md"), (SHADOW, "b.md")}


@pytest.fixture(autouse=True)
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope, as the real loader builds it: a target's readable shadow set,
    and its removal the caller does not hold; a shadow named as a target is read plain."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        if NS not in names:
            return LabelScope(targets=names)
        return LabelScope(
            targets=names,
            shadows={SHADOW: (READ,)},
            unheld={NS: (REMOVAL,)},
            loaded={SHADOW: frozenset({READ, HIDDEN})},
        )

    monkeypatch.setattr(label_scope, "_loader", load)


def _doc(namespace: str, uri: str, label: int, removed: Sequence[str]) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, reach_removed, ingested_at) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', '{uri}', 'text', 1, 'h-{uri}', {label},"
        f" {list(removed)}, toDateTime('2026-05-17 12:00:00', 'UTC'))"
    )


def _record(namespace: str, uri: str) -> str:
    """The document's current parse record, stored under the name the document is."""
    return (
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version,"
        " content_sha256, properties, version) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', 1, 'h-{uri}', map('status', 'accepted'), 1)"
    )


def _mark(n: int, namespace: str, uri: str) -> str:
    """An open mark on the document, stored under the name the document is."""
    return (
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, section_path, repo_ids, worst_state, sorts_last, returned_only, opened_at,"
        " oldest_alarm_at, changed_at, version) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', 's', 'code',"
        f" '00000000-0000-4000-8000-0000000000{n:02d}', ['Guide', 's'], ['r1'], 'changed', 0,"
        " 0, toDateTime64('2026-03-01 09:00:00', 3), toDateTime64('2026-03-01 09:00:00', 3),"
        " toDateTime64('2026-03-01 09:00:00', 3), 1)"
    )


def _episode(n: int, namespace: str, uri: str, label: int, *, withheld: int = 0) -> str:
    """The episode of the open mark `_mark` writes, carrying the label of the document
    version it describes, withheld from every reader when `withheld`."""
    return (
        "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause,"
        " mark_id, open, worst_state, opened_at, changed_at, version, label_set_id, withheld)"
        f" VALUES ('{ORG}', '{namespace}', '{uri}', 's', 'code',"
        f" '00000000-0000-4000-8000-0000000000{n:02d}', 1, 'changed',"
        " toDateTime64('2026-03-01 09:00:00', 3), toDateTime64('2026-03-01 09:00:00', 3), 1,"
        f" {label}, {withheld})"
    )


def _local(*rows: str) -> LocalCH:
    return LocalCH(
        "SET enable_quantized_codec = 1",
        *(ddl(t) for t in ("documents", "chunks", "chunk_supersessions", "document_parses")),
        *(ddl(t) for t in ("document_open_marks", "document_marks")),
        *rows,
    )


def _every_document(withheld: frozenset[str] = frozenset()) -> list[str]:
    """Each document of `DOCS`, its parse record, an open mark and its episode, withheld
    for the documents named in `withheld`."""
    statements = []
    for n, (namespace, uri, label, removed) in enumerate(DOCS, start=1):
        statements += [
            _doc(namespace, uri, label, removed),
            _record(namespace, uri),
            _mark(n, namespace, uri),
            _episode(n, namespace, uri, label, withheld=int(uri in withheld)),
        ]
    return statements


def _listed(rows: Sequence[Any]) -> set[tuple[str, str]]:
    return {(r["namespace"], r["source_uri"]) for r in rows}


@needs_clickhouse
async def test_the_property_filter_keeps_a_served_document_stored_in_the_shadow() -> None:
    """Fails when the filter reads the parse records of the targets alone: a labelled
    document the list serves drops out, since its record is stored under the shadow."""
    rows = await documents_repo.list_with_chunk_counts(
        ORG, [NS], property_equals={"status": "accepted"}, ch=_local(*_every_document())
    )
    assert _listed(rows) == SERVED


@needs_clickhouse
async def test_the_stale_lists_document_filter_keeps_a_served_document_stored_in_the_shadow() -> (
    None
):
    """The stale list's document filter (`documents_term`) means what the list's does:
    fails when its property filter reads the targets' records alone."""
    term = await documents_repo.documents_term(
        ORG,
        [NS],
        include_superseded=False,
        tag_filter=None,
        tags_none=(),
        dated=None,
        property_equals={"status": "accepted"},
        exclude_replaced=False,
        exclude=None,
    )
    params: dict[str, Any] = {}
    rows = await _local(*_every_document()).query_all(
        "SELECT namespace, source_uri FROM loom.documents FINAL"
        f" WHERE org = '{ORG}' AND {term(params)}",
        params,
    )
    assert _listed(rows) == SERVED


@needs_clickhouse
async def test_the_stale_filter_keeps_a_served_document_with_open_marks_in_the_shadow() -> None:
    """Fails when `stale` reads the open marks of the targets alone: a labelled document
    with an open mark drops out of the list."""
    selection = list_living.Selection(stale=True)
    rows = await documents_repo.list_with_chunk_counts(
        ORG,
        [NS],
        exclude=await selection.exclude(ORG, [NS], lambda params: ""),
        ch=_local(*_every_document()),
    )
    assert _listed(rows) == SERVED


@needs_clickhouse
async def test_a_served_shadow_document_whose_open_mark_is_withheld_is_not_stale() -> None:
    """The served shadow document's one open mark belongs to an episode withheld from
    every reader (carried while another text's parse was in force): fails when the
    `stale` filter or the stale_since page keeps the document for that mark, so its
    presence, the page's length and its cursor depend on a mark the caller cannot read."""
    ch = _local(*_every_document(withheld=frozenset({"b.md"})))
    selection = list_living.Selection(stale=True)
    rows = await documents_repo.list_with_chunk_counts(
        ORG, [NS], exclude=await selection.exclude(ORG, [NS], lambda params: ""), ch=ch
    )
    assert _listed(rows) == {(NS, "a.md")}
    page = await document_marks.stale_page(
        ORG, [NS], repo_id="", after=document_marks.STALE_START, limit=10, ch=ch
    )
    assert {(k.namespace, k.source_uri) for k in page} == {(NS, "a.md")}


@needs_clickhouse
async def test_the_stale_since_page_holds_the_served_documents_and_no_hidden_one() -> None:
    """Fails when the page reads the open marks of the targets alone (the labelled
    document drops out), or keeps a document the scope hides under either name (the page,
    its length and its cursor would then depend on a row the caller cannot read)."""
    page = await document_marks.stale_page(
        ORG,
        [NS],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        ch=_local(*_every_document()),
    )
    assert {(k.namespace, k.source_uri) for k in page} == SERVED


@needs_clickhouse
@pytest.mark.parametrize(
    ("kept", "listed"),
    [
        ({"a.md", "b.md", "c.md", "d.md"}, [NS, SHADOW]),
        ({"b.md"}, [SHADOW]),
        ({"c.md", "d.md"}, []),
    ],
    ids=["every document", "a served document in the shadow", "hidden documents alone"],
)
async def test_a_repo_candidate_is_kept_only_for_a_mark_the_scope_serves(
    kept: set[str], listed: list[str]
) -> None:
    """A `repo` list's readable candidate namespace counts toward its cap only when it
    holds an open mark in the repository that the scope serves, under its name or its
    shadow's, each name judged by the marks stored under it: fails when a name whose
    marks are all on hidden documents is kept, or one holding a served mark is dropped."""
    rows = [
        statement
        for n, (namespace, uri, label, removed) in enumerate(DOCS, start=1)
        if uri in kept
        for statement in (
            _doc(namespace, uri, label, removed),
            _mark(n, namespace, uri),
            _episode(n, namespace, uri, label),
        )
    ]
    found = await document_marks.served_mark_namespaces(ORG, [NS, SHADOW], "r1", ch=_local(*rows))
    assert found == listed


@needs_clickhouse
@pytest.mark.parametrize(
    ("withheld", "listed"), [(1, []), (0, [SHADOW])], ids=["withheld", "served"]
)
async def test_a_repo_candidates_shadow_mark_counts_only_with_a_served_episode(
    withheld: int, listed: list[str]
) -> None:
    """A candidate whose own mark is on a document the scope hides is kept by its shadow's
    name for a document in its shadow the scope serves only when that document's mark is
    served too: an open row carries no label, so its episode decides
    (`served_open_rows`). Fails when the mark of a served shadow document whose episode
    is withheld keeps the shadow's name, or one whose episode is served does not."""
    rows = [
        _doc(NS, "d.md", 0, (REMOVAL,)),
        _mark(4, NS, "d.md"),
        _episode(4, NS, "d.md", 0),
        _doc(SHADOW, "b.md", READ, ()),
        _mark(2, SHADOW, "b.md"),
        _episode(2, SHADOW, "b.md", READ, withheld=withheld),
    ]
    found = await document_marks.served_mark_namespaces(ORG, [NS, SHADOW], "r1", ch=_local(*rows))
    assert found == listed


@needs_clickhouse
async def test_a_repo_candidate_the_scope_leaves_nothing_out_of_is_kept_unread() -> None:
    """Only a candidate whose own rows the scope leaves out is judged, under a scope of
    its own: fails when the statement binds another candidate, or drops one it did not
    judge. NS's one mark is on a document the scope hides; `other` holds none and is
    kept unread."""
    ch = RecordedCH(*_local(_doc(NS, "d.md", 0, (REMOVAL,)), _mark(4, NS, "d.md")).setup)
    assert await document_marks.served_mark_namespaces(ORG, ["other", NS], "r1", ch=ch) == ["other"]
    assert len(ch.answers) == 1
    assert not any("other" in repr(value) for value in ch.answers[0][1].values())


@pytest.mark.parametrize(
    "found",
    [
        LabelScope(targets=(NS,)),
        LabelScope(targets=(NS,), shadows={SHADOW: (READ,)}, loaded={SHADOW: frozenset({READ})}),
    ],
    ids=["plain filter", "reads a shadow set"],
)
async def test_a_repo_candidate_no_scope_can_drop_sends_no_statement(
    found: LabelScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A candidate is a namespace's own name, whose marks a scope that leaves out none of
    its own rows serves, whatever it hides in the shadow: fails when such a scope sends
    a statement, or drops a candidate."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(found, targets=tuple(targets or ()))

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = AsyncMock()
    assert await document_marks.served_mark_namespaces(ORG, [NS], "r1", ch=ch) == [NS]
    assert ch.mock_calls == []


@needs_clickhouse
@pytest.mark.parametrize(
    ("names", "kept", "listed"),
    [
        ([SHADOW], {"b.md"}, [SHADOW]),
        ([SHADOW], {"c.md"}, []),
        ([SHADOW], {"a.md", "c.md"}, []),
    ],
    ids=[
        "a served document in the shadow",
        "a hidden document in the shadow",
        "a served document under the target's name alone",
    ],
)
async def test_a_repo_candidates_shadow_name_is_kept_only_for_a_mark_served_under_it(
    names: list[str], kept: set[str], listed: list[str]
) -> None:
    """A derived shadow's name, judged alone, stands for its target under the target's
    scope and is judged by the marks stored under it: fails when it is kept for a mark on
    a document the scope hides, or for one under its target's name."""
    rows = [
        statement
        for n, (namespace, uri, label, removed) in enumerate(DOCS, start=1)
        if uri in kept
        for statement in (
            _doc(namespace, uri, label, removed),
            _mark(n, namespace, uri),
            _episode(n, namespace, uri, label),
        )
    ]
    found = await document_marks.served_mark_namespaces(ORG, names, "r1", ch=_local(*rows))
    assert found == listed


@pytest.mark.parametrize(
    ("found", "names", "listed"),
    [
        (LabelScope(targets=(NS,)), [SHADOW], []),
        (LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)}), [SHADOW], []),
        (
            LabelScope(
                targets=(NS,), shadows={SHADOW: (READ,)}, loaded={SHADOW: frozenset({READ})}
            ),
            [NS, SHADOW],
            [NS],
        ),
    ],
    ids=[
        "a shadow the plain filter reads no set of",
        "a shadow a scope of removals alone reads no set of",
        "a shadow whose target its own name keeps",
    ],
)
async def test_a_repo_candidates_shadow_name_no_read_can_keep_sends_no_statement(
    found: LabelScope, names: list[str], listed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow's name is dropped with no statement where its target's scope reads no set
    of it, the plain filter or one that leaves the target's removed rows out, and where
    its target's own name is kept unread in the same judgement: fails when any of them
    sends a statement, or such a name is kept."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(found, targets=tuple(targets or ()))

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = AsyncMock()
    assert await document_marks.served_mark_namespaces(ORG, names, "r1", ch=ch) == listed
    assert ch.mock_calls == []


@needs_clickhouse
async def test_a_stale_since_page_with_a_document_filter_reads_the_documents_once() -> None:
    """A document filter's term reads the documents under the request's label condition,
    so the page leaves the condition to it: fails when the page keeps a document the scope
    hides or drops a served one stored in the shadow, or reads `loom.documents` a second
    time for the condition."""
    term = await documents_repo.documents_term(
        ORG,
        [NS],
        include_superseded=False,
        tag_filter=None,
        tags_none=["draft"],
        dated=None,
        property_equals=None,
        exclude_replaced=False,
        exclude=None,
    )
    ch = RecordedCH(*_local(*_every_document()).setup)
    page = await document_marks.stale_page(
        ORG,
        [NS],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        documents_term=term,
        ch=ch,
    )
    assert {(k.namespace, k.source_uri) for k in page} == SERVED
    [(sql, _, _)] = ch.answers
    assert sql.count("FROM loom.documents") == 1


@needs_clickhouse
async def test_a_later_stale_since_page_reads_the_label_condition_past_its_cursor() -> None:
    """A later page reads the label condition only over the marked documents past its
    cursor: fails when that read is not bounded by the cursor, or when the page past the
    target's served document keeps a hidden one under either name or drops the served
    shadow document."""
    ch = RecordedCH(*_local(*_every_document()).setup)
    since = datetime(2026, 3, 1, 9, 0, 0)
    page = await document_marks.stale_page(
        ORG, [NS], repo_id="", after=(False, since, NS, "a.md"), limit=10, ch=ch
    )
    assert [(k.namespace, k.source_uri) for k in page] == [(SHADOW, "b.md")]
    [(sql, _, _)] = ch.answers
    assert sql.count("{c_uri:String}") == 2  # the page's keyset and the label read's


@needs_clickhouse
async def test_a_stale_since_pages_label_read_takes_the_pages_address_filter() -> None:
    """With no document filter the page reads the label condition over the documents that
    hold a mark it keeps: fails when that read leaves the address filter out, so it reads
    the documents of every marked address, or the page keeps a document the scope hides."""
    ch = RecordedCH(*_local(*_every_document()).setup)
    page = await document_marks.stale_page(
        ORG,
        [NS],
        repo_id="",
        after=document_marks.STALE_START,
        limit=10,
        uri_prefixes=["b", "c"],
        ch=ch,
    )
    assert {(k.namespace, k.source_uri) for k in page} == {(SHADOW, "b.md")}
    [(sql, _, _)] = ch.answers
    assert sql.count("startsWith(source_uri, {pfx0:String})") == 2


@needs_clickhouse
@pytest.mark.parametrize(
    "read",
    [
        pytest.param(documents_repo.list_rows_at, id="list_rows_at"),
        pytest.param(documents_repo.owner_rows_at, id="owner_rows_at"),
        pytest.param(documents_repo.admitted_at, id="admitted_at"),
    ],
)
async def test_a_read_at_shadow_addresses_serves_only_what_the_scope_admits(read: Any) -> None:
    """The keyed reads at addresses (the stale_since order's page rows, the owner columns
    `inspect` reads, and `admitted_at`, which callers decide access from) judge a shadow's
    address under its target's scope: fails when the scope names the shadow as its target,
    whose plain filter admits a row of a label set the caller does not read."""
    found = await read(
        ORG, [(SHADOW, "b.md"), (SHADOW, "c.md"), (NS, "d.md")], ch=_local(*_every_document())
    )
    assert (found if isinstance(found, set) else _listed(found)) == {(SHADOW, "b.md")}


@needs_clickhouse
async def test_the_protected_filter_keeps_a_shadow_document_under_its_targets_prefix() -> None:
    """A write of a labelled document is judged by its target's rules, so a prefix of the
    target covers it: fails when the filter keys the prefixes by the stored name, which no
    shadow row holds."""
    ch = _local(
        _doc(NS, "rfc/1.md", 0, ()),
        _doc(SHADOW, "rfc/2.md", READ, ()),
        _doc(SHADOW, "rfc/3.md", HIDDEN, ()),
        _doc(SHADOW, "notes/4.md", READ, ()),
        _doc("other", "rfc/5.md", 0, ()),
    )
    rows = await documents_repo.list_with_chunk_counts(
        ORG,
        [NS, "other"],
        exclude=lambda params: documents_repo.protected_term(params, [(NS, "rfc/")]),
        ch=ch,
    )
    assert _listed(rows) == {(NS, "rfc/1.md"), (SHADOW, "rfc/2.md")}


def _list_row(namespace: str, uri: str) -> DocumentListRow:
    row = {
        "namespace": namespace,
        "source_uri": uri,
        "title": "T",
        "source_class": "asserted",
        "tags": [],
        "ingested_at": AT,
        "superseded_at": None,
        "chunk_count": 1,
        "version": 1,
        "content_sha256": f"h-{uri}",
        "protected_by": "",
    }
    return cast(DocumentListRow, row)


RULES = {NS: review_rules_of([{"prefix": "rfc/", "set_by": "human:dana", "set_at": AT}])}


def test_a_shadow_rows_protection_fields_name_its_targets_prefix() -> None:
    """Fails when a list row looks its rules up by the stored name: a labelled document
    under a protected prefix of its target is listed as unprotected."""
    page = [_list_row(SHADOW, "rfc/2.md"), _list_row(SHADOW, "notes/4.md")]
    facts = document_reads.ListFacts(rules=RULES)
    input = KnowledgeListInput(org=ORG, namespace=NS)
    out = [e.model_dump() for e in document_reads.list_entries(page, input, facts)]
    assert [(e.get("protected"), e.get("protected_prefix")) for e in out] == [
        (True, "rfc/"),
        (None, None),
    ]


def _stored(namespace: str, uri: str, protected_by: str) -> DocumentRow:
    """A live document at `uri` stored under `namespace`, in the shadow under READ."""
    return DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=uri,
        doc_id="11111111-1111-1111-1111-111111111111",
        title="T",
        content="text",
        version=1,
        revision=1,
        ingested_at=AT,
        label_set_id=READ if namespace == SHADOW else 0,
        protected_by=protected_by,
        protected_at=AT if protected_by else None,
    )


@pytest.mark.parametrize(
    ("uri", "protected_by", "prefix"),
    [("rfc/2.md", "", "rfc/"), ("notes/4.md", "human:dana", None)],
    ids=["target prefix", "one by one"],
)
async def test_a_get_and_a_list_answer_one_protection_for_a_shadow_document(
    monkeypatch: pytest.MonkeyPatch, uri: str, protected_by: str, prefix: str | None
) -> None:
    """A document stored in the shadow is judged by its target's rules: fails when
    `knowledge.get` reads the shadow's rules, which no one sets, and answers a document
    under the target's protected prefix as unprotected, with a write note that tells an
    agent it may write it, while the list says it is protected."""
    stored: dict[str, DocumentRow] = {}

    async def get_one(org: str, namespace: str, at: str, **_: Any) -> DocumentRow | None:
        return stored.get(namespace) if at == uri else None

    async def shown(*_: Any, **__: Any) -> bool:
        return False

    async def rules_for_reader(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        return {ns: RULES.get(ns, NO_RULES) for ns in namespaces}

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(copy_freshness, "hidden", shown)
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(document_rules, "rules_for_reader", rules_for_reader)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "sa:writer")
    answers = []
    for namespace in (NS, SHADOW):
        stored.clear()
        stored[namespace] = _stored(namespace, uri, protected_by)
        got = await document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=uri)
        )
        answers.append((got.protected, got.protected_prefix, got.write_note))
    assert answers[1] == answers[0]
    assert answers[0][:2] == (True, prefix)
    row = cast(DocumentListRow, {**_list_row(SHADOW, uri), "protected_by": protected_by})
    input = KnowledgeListInput(org=ORG, namespace=NS)
    facts = document_reads.ListFacts(rules=RULES)
    (listed,) = [e.model_dump() for e in document_reads.list_entries([row], input, facts)]
    assert (listed["protected"], listed["protected_prefix"]) == (True, prefix)


def test_a_shadow_rows_write_mode_is_judged_by_its_targets_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The marks' notes word the verdict the caller's write would get: fails when a
    labelled document under its target's protected prefix reads as open to an agent's
    write, which the target's rules refuse."""
    monkeypatch.setattr(document_rules, "review_actor", lambda: "sa:writer")
    owner = TextOwner(kind="loom")
    row = cast(Any, {**_list_row(SHADOW, "rfc/2.md"), "protected_by": ""})
    assert list_living._mode(row, owner, RULES) == "protected"
    target = cast(Any, {**_list_row(NS, "rfc/1.md"), "protected_by": ""})
    assert list_living._mode(target, owner, RULES) == "protected"


def _steward(uri: str) -> StewardshipItem:
    """A document item of the target, its steward the caller."""
    return StewardshipItem(target_kind="document", target_key=uri, steward=DANA, responsible=DANA)


async def test_a_stale_pages_stewards_are_read_from_the_rows_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document stored in a shadow is named by an item of its target: fails when the
    page derives the items under the shadow's name, which holds none and costs a read
    whose failure marks the list's stewards unread, or looks a shadow row's steward up
    there."""
    derived: list[str] = []

    async def attention(org: str, namespace: str, now: datetime) -> stewardship.Attention:
        derived.append(namespace)
        return stewardship.Attention(items=(_steward("b.md"),))

    monkeypatch.setattr(stewardship, "attention", attention)
    rows = [_list_row(SHADOW, "b.md"), _list_row(NS, "a.md"), _list_row(SHADOW, "x.md")]
    found = await list_living._page_attention(ORG, rows, list_living.Selection(stale=True))
    assert derived == [NS]
    stewards = list_living._document_stewards(found)
    assert list_living._stewards(stewards, (SHADOW, "b.md")) == (DANA, DANA)
    assert list_living._stewards(stewards, (NS, "a.md")) == ("", "")


@needs_clickhouse
async def test_mine_keeps_a_document_the_caller_stewards_stored_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item of the target names its document under either name, and the list's label
    condition decides which it serves: fails when `mine` keys the item by the target's
    name alone (a labelled document the caller stewards drops out), or serves a stewarded
    document the scope hides."""

    async def spellings(org: str) -> frozenset[str]:
        return frozenset({DANA})

    monkeypatch.setattr(stewardship, "caller_spellings", spellings)
    items = (_steward("b.md"), _steward("c.md"), _steward("a.md"))
    mine = await list_living._mine(ORG, {NS: stewardship.Attention(items=items)})
    term = list_living.Selection(mine=mine)._mine_term()
    rows = await documents_repo.list_with_chunk_counts(
        ORG, [NS], exclude=term, ch=_local(*_every_document())
    )
    assert _listed(rows) == SERVED


def _chunk(
    namespace: str, uri: str, *, label: int = 0, removed: Sequence[str] = (), version: int = 1
) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx,"
        " doc_version, content, content_sha256, embedding_dim, embedding, reach_removed,"
        f" label_set_id) VALUES ('{ORG}', '{namespace}', '{MODEL}', '{uri}', 0, {version},"
        " 'text', 'h-chunk', 3072, arrayWithConstant(3072, toBFloat16(0.1)),"
        f" {list(removed)}, {label})"
    )


def _retired(namespace: str, uri: str, version: int = 1) -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri,"
        f" doc_version, superseded_at) VALUES ('{ORG}', '{namespace}', '{MODEL}', '{uri}',"
        f" {version}, toDateTime('2026-05-17 12:00:00', 'UTC'))"
    )


@needs_clickhouse
async def test_the_duplicate_chunk_count_counts_the_chunks_the_caller_reads() -> None:
    """Fails when the count reads the target with no label condition (a chunk carrying a
    removal the caller does not hold counts, a served shadow chunk does not), or reads the
    shadow's chunks without its retirements (a retired chunk counts)."""
    ch = _local(
        _chunk(NS, "self.md"),
        _chunk(NS, "a.md"),
        _chunk(NS, "d1.md", removed=(REMOVAL,)),
        _chunk(NS, "d2.md", removed=(REMOVAL,)),
        _chunk(SHADOW, "b.md", label=READ),
        _chunk(SHADOW, "c.md", label=HIDDEN),
        _chunk(SHADOW, "r.md", label=READ),
        _retired(SHADOW, "r.md"),
    )
    n = await knowledge_repo.count_matching_chunk_hashes(
        ORG, NS, ["h-chunk"], excluding_source_uri="self.md", ch=ch
    )
    assert n == 2  # a.md and b.md
