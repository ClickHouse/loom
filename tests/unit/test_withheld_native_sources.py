"""A native source set to withhold, past its deletion bound, as the readers see it
(`copy_freshness.Withheld` with `tagged` or `unread_native`, and `kept`).

A defect these fail on: an address judged without its document's tags; a namespace with a
native withhold missing from `namespaces`; a statement term that names a column of its own
table besides `namespace` and `source_uri`, or binds no org; a native term that does not
mark its task's statements as decision statements, or a copy term that does; a tags read
for a namespace with no native withhold, or one per address; a failed tags read that
serves an address; a strict reader that takes a source withheld because its registration
or clock was not read for one past its bound; a counted statement that serves a withheld
native document or counts it as a copy; and a hit page, a page of rows or a stored
reference that keeps a withheld native document.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.core import ch
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import copy_freshness, coverage_tally, document_state, hit_documents
from server.knowledge.app.copy_freshness import StampsUnread, Withheld
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.store import documents
from server.knowledge.store.documents import DocumentHead
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH

ORG, NS, OTHER = "acme", "team", "ops"
SID = "11111111-1111-4111-8111-111111111111"
COPY = assigned_uri(SID, "page")
TAGGED = Withheld(org=ORG, tagged=frozenset({(NS, "source:wiki")}))
UNREAD = Withheld(org=ORG, unread_native=frozenset({NS}))
# `wiki` withheld because its registration or clocks row was not read.
CLOCKS = Withheld(org=ORG, tagged=frozenset({(NS, "source:wiki")}), unread_clocks=frozenset({NS}))
TAGS = "groupUniqArrayArray(tags)"
DOC_TAGS = {
    "kb/wiki.md": ["source:wiki", "team:docs"],
    "kb/notes.md": ["source:notes"],
    "kb/own.md": ["draft"],
}


@pytest.mark.parametrize(
    ("held", "namespace", "uri", "tags", "hidden"),
    [
        (TAGGED, NS, "kb/wiki.md", ["source:wiki"], True),
        (TAGGED, NS, "kb/notes.md", ["source:notes"], False),
        (TAGGED, OTHER, "kb/wiki.md", ["source:wiki"], False),  # another namespace's source
        (TAGGED, NS, "kb/own.md", [], False),
        (UNREAD, NS, "kb/notes.md", ["source:notes"], True),  # any source's document
        (UNREAD, NS, "kb/own.md", ["draft"], False),
        (UNREAD, OTHER, "kb/notes.md", ["source:notes"], False),
        (TAGGED, NS, COPY, ["source:wiki"], False),  # a copy follows its stamps alone
    ],
)
def test_hides_address_follows_the_tags(
    held: Withheld, namespace: str, uri: str, tags: list[str], hidden: bool
) -> None:
    assert held.hides_address(namespace, uri, tags=tags) is hidden


def test_namespaces_hold_every_field_s_namespace() -> None:
    held = Withheld(
        pairs=frozenset({("a", SID)}),
        unread=frozenset({"b"}),
        org=ORG,
        tagged=frozenset({("c", "source:wiki")}),
        unread_native=frozenset({"d"}),
    )
    assert held.namespaces == {"a", "b", "c", "d"} and held
    assert TAGGED and not TAGGED.holds_copies and TAGGED.needs_tags(NS)
    assert not TAGGED.needs_tags(OTHER) and not Withheld().needs_tags(NS)


def _outside_subquery(term: str) -> str:
    """`term` with its `loom.documents` subquery cut out."""
    start = term.index("(SELECT")
    depth = 0
    for at in range(start, len(term)):
        depth += {"(": 1, ")": -1}.get(term[at], 0)
        if depth == 0:
            return term[:start] + term[at + 1 :]
    raise AssertionError("unbalanced term")


async def test_the_term_names_the_address_alone_outside_its_subquery() -> None:
    params: dict[str, Any] = {}
    term = TAGGED.sql(params)
    assert term.startswith("NOT (namespace, source_uri) IN (SELECT") and "loom.documents" in term
    outside = _outside_subquery(term.removeprefix("NOT "))
    names = set(re.findall(r"\b[a-z_]+\b", outside))
    assert names <= {"namespace", "source_uri", "in"}, names
    assert params["wh_org"] == ORG and params["wh_tagged"] == [(NS, "source:wiki")]
    assert Withheld().sql({}) == "" and Withheld(org=ORG).sql({}) == ""
    # A counted statement marks a withheld native document held.
    held, stale, audience = TAGGED.held_sql({})
    assert held.startswith("(namespace, source_uri) IN (SELECT") and stale == "0"
    assert audience == ""


async def test_a_native_term_marks_its_task_s_statements_as_decision_statements() -> None:
    copies = Withheld(pairs=frozenset({(NS, SID)}))
    assert copies.sql({}) and copies.held_sql({})
    assert not ch.decision_reads_var.get()
    TAGGED.sql({})
    assert ch.decision_reads_var.get()


async def test_a_native_term_in_a_counted_read_serves_and_counts_nothing_of_it() -> None:
    """A native withhold alone runs the plain statement; beside copies, its held rows are
    not served and not counted as copies."""
    sent: list[Any] = []

    async def read(terms: Any) -> list[dict[str, Any]]:
        sent.append(terms)
        if terms is None:
            return [{"namespace": NS, "source_uri": "kb/own.md"}]
        return [
            {"namespace": NS, "source_uri": "kb/wiki.md", "held": 1, "stale": 0},
            {"namespace": NS, "source_uri": COPY, "held": 1, "stale": 0},
            {"namespace": NS, "source_uri": "kb/own.md", "held": 0, "stale": 0},
        ]

    with coverage_tally.collect() as tally:
        assert await copy_freshness.counted_rows(TAGGED, {}, 1, read) == [
            {"namespace": NS, "source_uri": "kb/own.md"}
        ]
        assert sent == [None]
        both = Withheld(
            pairs=frozenset({(NS, SID)}), org=ORG, tagged=frozenset({(NS, "source:wiki")})
        )
        rows = await copy_freshness.counted_rows(both, {}, 1, read)
        assert [r["source_uri"] for r in rows] == ["kb/own.md"]
    assert tally.withheld == {"unverified_copy": {(NS, COPY)}}


class _Tags:
    """The tags read, as `documents.tags_of` sends it, counted, and a switch that fails it."""

    def __init__(self) -> None:
        self.fail = False
        self.decision: list[bool] = []
        self.ch = RecordingCH().on(TAGS, self._rows)

    def _rows(self, _sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.decision.append(ch.decision_reads_var.get())
        if self.fail:
            raise ConnectionError("store down")
        return [{"source_uri": u, "tags": DOC_TAGS[u]} for u in params["uris"] if u in DOC_TAGS]

    async def kept(self, held: Withheld, uris: list[str], **kw: Any) -> list[str]:
        return await copy_freshness.kept(held, ORG, NS, uris, ch=self.ch, **kw)


async def test_kept_reads_the_tags_once_for_a_list_and_only_under_a_native_withhold() -> None:
    tags = _Tags()
    uris = [*DOC_TAGS, COPY, "kb/absent.md"]
    assert await tags.kept(Withheld(), uris) == uris
    assert await tags.kept(Withheld(pairs=frozenset({(NS, SID)})), uris) == [
        *DOC_TAGS,
        "kb/absent.md",
    ]
    assert not tags.ch.calls

    assert await tags.kept(TAGGED, uris) == ["kb/notes.md", "kb/own.md", COPY, "kb/absent.md"]
    (statement,) = tags.ch.statements(TAGS)
    assert statement.params["uris"] == sorted({*DOC_TAGS, "kb/absent.md"})
    assert tags.decision == [True]
    assert await tags.kept(UNREAD, uris) == ["kb/own.md", COPY, "kb/absent.md"]


async def test_a_failed_tags_read_leaves_out_every_address_that_is_no_copy() -> None:
    degradations.begin()
    tags = _Tags()
    tags.fail = True
    assert await tags.kept(TAGGED, ["kb/own.md", COPY]) == [COPY]
    assert degradations.current() == ["knowledge: source_withhold_unread"]
    with pytest.raises(StampsUnread):
        await tags.kept(TAGGED, ["kb/own.md"], strict=True)
    # Unread cards refuse a strict reader of a native address, never of a copy alone.
    with pytest.raises(StampsUnread):
        await copy_freshness.kept(UNREAD, ORG, NS, ["kb/own.md"], strict=True)
    assert await copy_freshness.kept(UNREAD, ORG, NS, [COPY], strict=True) == [COPY]


async def test_an_unread_clock_withholds_its_source_and_refuses_a_strict_reader() -> None:
    tags = _Tags()
    uris = [*DOC_TAGS, COPY]
    assert await tags.kept(CLOCKS, uris) == ["kb/notes.md", "kb/own.md", COPY]
    with pytest.raises(StampsUnread):
        await tags.kept(CLOCKS, ["kb/notes.md"], strict=True)
    assert await tags.kept(CLOCKS, [COPY], strict=True) == [COPY]
    # Another namespace's clocks were read: its strict reader is answered.
    assert await copy_freshness.kept(CLOCKS, ORG, OTHER, ["kb/wiki.md"], strict=True) == [
        "kb/wiki.md"
    ]
    (statement,) = tags.ch.statements(TAGS)
    assert statement.params["uris"] == sorted(DOC_TAGS)


def _hit(uri: str, tags: list[str], namespace: str = NS) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=0,
        content="text",
        tags=tags,
        distance=0.1,
        similarity=0.9,
        namespace=namespace,
    )


async def test_a_hit_page_and_a_page_of_rows_leave_a_withheld_native_document_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[tuple[str, str]]] = []
    namespaces: list[list[str]] = []

    async def withheld(org: str, names: Any, **_: Any) -> Withheld:
        namespaces.append(list(names))
        return TAGGED

    async def page_documents(org: str, keys: Any) -> list[Any]:
        asked.append(list(keys))
        return []

    async def tags_of(org: str, namespace: str, uris: Any, **_: Any) -> dict[str, list[str]]:
        return {u: DOC_TAGS[u] for u in uris if u in DOC_TAGS}

    async def no_sync(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(documents, "tags_of", tags_of)
    monkeypatch.setattr(hit_documents.documents, "page_documents", page_documents)
    monkeypatch.setattr(hit_documents.synced_from, "fill", no_sync)

    hits = [_hit("kb/wiki.md", ["source:wiki"]), _hit("kb/notes.md", ["source:notes"])]
    await hit_documents.fill(ORG, hits)
    assert [h.source_uri for h in hits] == ["kb/notes.md"]
    assert asked == [[(NS, "kb/notes.md")]]

    # A namespace that holds only native addresses is asked too.
    keys = [(NS, "kb/wiki.md"), (NS, "kb/own.md")]
    await hit_documents.page_rows(ORG, keys)
    assert asked[-1] == [(NS, "kb/own.md")] and namespaces[-1] == [NS]


async def test_a_stored_reference_finds_no_withheld_native_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = DocumentHead(20, "a" * 64, "-", 1, False)
    found: dict[str, Any] = {"held": TAGGED, "tags_fail": False, "asked": []}

    async def withheld(org: str, names: Any, **_: Any) -> Withheld:
        return found["held"]

    async def tags_of(org: str, namespace: str, uris: Any, **_: Any) -> dict[str, list[str]]:
        if found["tags_fail"]:
            raise ConnectionError("store down")
        return {u: DOC_TAGS[u] for u in uris if u in DOC_TAGS}

    async def document_heads(org: str, namespace: str, uris: Any, **_: Any) -> Any:
        found["asked"].append(list(uris))
        return dict.fromkeys(uris, head)

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(documents, "tags_of", tags_of)
    monkeypatch.setattr(documents, "document_heads", document_heads)

    states = await document_state.head_states(ORG, NS, ["kb/wiki.md", "kb/own.md"])
    assert sorted(states) == ["kb/own.md"] and found["asked"] == [["kb/own.md"]]

    for unread in (UNREAD, CLOCKS):
        found["held"] = unread
        with pytest.raises(StampsUnread):
            await document_state.head_states(ORG, NS, ["kb/own.md"])
    found["held"], found["tags_fail"] = TAGGED, True
    with pytest.raises(StampsUnread):
        await document_state.head_states(ORG, NS, ["kb/own.md"])
