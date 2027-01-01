"""`on_hold`, `hold_ids` and `documents_on_hold`: answered to a namespace admin, left out
of anyone else's answer and of every answer narrowed to an audience, and never a reason
for a read to fail."""

from __future__ import annotations

import asyncio
import dataclasses
from contextlib import AbstractContextManager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, reach
from server.auth import context as auth_context
from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeGetOutput,
    KnowledgeListInput,
    _KnowledgeListEntry,
)
from server.knowledge.api.models_sources import KnowledgeSourceDocument
from server.knowledge.app import (
    copy_freshness,
    document_reads,
    document_rules,
    legal_holds,
    source_access,
)
from server.knowledge.domain.document_review import NO_RULES
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import legal_holds as store
from server.knowledge.store.documents import DocumentRow
from tests.unit.legal_holds_fake import NS, ORG, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture


@pytest.fixture
def held(world: HoldsWorld) -> HoldsWorld:
    world.seed(7, ("source", "a"))
    world.seed(9, ("document", "docs://b/1"))
    return world


def _rows() -> list[Any]:
    return [
        SimpleNamespace(
            namespace=NS, source_uri="docs://a/1", tags=["source:a"], on_hold=None, hold_ids=None
        ),
        SimpleNamespace(
            namespace=NS, source_uri="docs://b/1", tags=["source:b"], on_hold=None, hold_ids=None
        ),
        SimpleNamespace(
            namespace=NS, source_uri="docs://c/1", tags=[], on_hold=None, hold_ids=None
        ),
    ]


def test_an_admin_reads_which_documents_are_held(held: HoldsWorld) -> None:
    rows = _rows()
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert [(r.on_hold, r.hold_ids) for r in rows] == [
        (True, ["H-7"]),
        (True, ["H-9"]),
        (False, []),
    ]


def test_anyone_else_reads_no_field(held: HoldsWorld) -> None:
    held.admin = False
    rows = _rows()
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert all(r.on_hold is None and r.hold_ids is None for r in rows)


def test_unread_holds_leave_the_fields_out(held: HoldsWorld) -> None:
    held.unreadable = True
    rows = _rows()
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert all(r.on_hold is None for r in rows)


def _other(uri: str, *tags: str) -> Any:
    return SimpleNamespace(
        namespace="other", source_uri=uri, tags=list(tags), on_hold=None, hold_ids=None
    )


def test_a_page_of_several_namespaces_reads_their_holds_at_once(held: HoldsWorld) -> None:
    held.seed(3, ("source", "a"), ns="other")
    rows = [*_rows(), _other("docs://o/1", "source:a")]
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert held.active_reads == [[NS, "other"]]
    assert (rows[0].hold_ids, rows[-1].hold_ids) == (["H-7"], ["H-3"])


def test_a_namespace_past_the_hold_limit_leaves_only_its_fields_out(held: HoldsWorld) -> None:
    for n in range(10, 211):
        held.seed(n, ("document", f"docs://x/{n}"), ns="other")
    rows = [*_rows(), _other("docs://o/1")]
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert rows[0].on_hold is True and rows[-1].on_hold is None


# ============================================================
# A document stored in the target's derived shadow
# ============================================================

SHADOW = naming.shadow_of(NS)


@pytest.fixture
def target_admin(held: HoldsWorld, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The caller administers the target `NS` alone, as no grant names its shadow; the
    namespaces the gate was asked the admin role on."""
    seen: list[str] = []

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        seen.append(ns)
        return ns == NS

    monkeypatch.setattr(authz, "row_reach", row_reach)
    return seen


def _list_row(namespace: str, uri: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "title": "A",
        "source_class": "",
        "tags": [],
        "ingested_at": datetime(2026, 12, 3),
        "superseded_at": None,
        "chunk_count": 1,
    }


def _shadow_doc(uri: str, *tags: str) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=SHADOW,
        source_uri=uri,
        doc_id="11111111-1111-1111-1111-111111111111",
        title="A",
        content="text",
        tags=list(tags),
        version=1,
        revision=1,
        ingested_at=datetime(2026, 12, 3),
        label_set_id=7,
    )


def test_a_list_shows_a_shadow_documents_hold_to_an_admin_of_the_target(
    held: HoldsWorld, target_admin: list[str]
) -> None:
    """A delete of a document stored in the shadow is refused by its target's holds: fails
    when a list page or a directory listing reads the holds of the shadow, which holds
    none, and shows such a document as held by nothing, or shows no hold field to an
    admin of the target."""
    page = [
        {**_list_row(SHADOW, "docs://a/1"), "tags": ["source:a"]},
        _list_row(SHADOW, "docs://c/1"),
        _list_row(NS, "docs://b/1"),
    ]
    input = KnowledgeListInput(org=ORG, namespace=NS)
    held_sets = asyncio.run(legal_holds.admin_held_sets(ORG, [r["namespace"] for r in page]))
    renderer = document_reads._ListRenderer(
        document_reads.ListRequest(input, (NS,), None), held=held_sets
    )
    rows = renderer.render(cast(Any, page), []).rows
    directory = [
        SimpleNamespace(namespace=SHADOW, source_uri=uri, tags=tags, on_hold=None, hold_ids=None)
        for uri, tags in (("docs://a/1", ["source:a"]), ("docs://c/1", []))
    ]
    asyncio.run(legal_holds.fill_document_rows(ORG, directory))
    shown = [(r.source_uri, r.on_hold, r.hold_ids) for r in (*rows, *directory)]
    assert shown == [
        ("docs://a/1", True, ["H-7"]),
        ("docs://c/1", False, []),
        ("docs://b/1", True, ["H-9"]),
        ("docs://a/1", True, ["H-7"]),
        ("docs://c/1", False, []),
    ]
    assert set(target_admin) == {NS} and held.active_reads == [[NS], [NS]]


def test_a_get_shows_a_shadow_documents_hold_to_an_admin_of_the_target(
    held: HoldsWorld, target_admin: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge.get` of a document stored in the shadow answers no hold field
    to an admin of the target, whose holds refuse its delete, as for a mirrored copy."""
    doc = _shadow_doc("docs://a/1", "source:a")

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> DocumentRow | None:
        return doc if (namespace, uri) == (SHADOW, doc.source_uri) else None

    async def shown(*_: Any, **__: Any) -> bool:
        return False

    async def rules_for_reader(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        return dict.fromkeys(namespaces, NO_RULES)

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(copy_freshness, "hidden", shown)
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )

    async def reads_the_shadow(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        shadows = {SHADOW: (doc.label_set_id,)} if NS in names else {}
        return LabelScope(targets=names, shadows=shadows, loaded={SHADOW: frozenset({7})})

    monkeypatch.setattr(document_rules, "rules_for_reader", rules_for_reader)
    monkeypatch.setattr(label_scope, "_loader", reads_the_shadow)
    got = asyncio.run(
        document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=doc.source_uri)
        )
    )
    assert (got.found, got.on_hold, got.hold_ids) == (True, True, ["H-7"])
    assert set(target_admin) == {NS}


def test_a_source_reads_its_holds_and_documents(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def counts(org: str, namespace: str, **_: Any) -> dict[str, int]:
        return {"source:a": 31}

    monkeypatch.setattr(store, "on_hold_by_source", counts)
    held.defer("docs://a/1", "a", "source_retired")
    held.defer("docs://a/2", "a", "retention")
    held.defer("docs://a/3", "a", "retention")
    entries = [SimpleNamespace(name="a"), SimpleNamespace(name="b")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert vars(entries[0]) == {
        "name": "a",
        "on_hold": True,
        "hold_ids": ["H-7"],
        "documents_on_hold": 31,
        "deferred_deletions": {"retention": 2, "source_retired": 1},
        "hold_counts_withheld": None,
    }
    assert vars(entries[1]) == {
        "name": "b",
        "on_hold": False,
        "hold_ids": [],
        "documents_on_hold": 0,
        "deferred_deletions": {},
        "hold_counts_withheld": None,
    }


# Each reader's label scope of the namespace, in an org that may hold a labelled row, and
# whether a source's held count judges a deleted head by the derived shadow's rows.
_SHADOW_READERS = {
    "reads every set": (LabelScope(targets=(NS,), shadows={naming.shadow_of(NS): (3, 7)}), False),
    "reads one set": (LabelScope(targets=(NS,), shadows={naming.shadow_of(NS): (3,)}), True),
    "no caller": (LabelScope(targets=(NS,)), False),
}


@pytest.mark.parametrize("reader", sorted(_SHADOW_READERS))
def test_a_sources_held_count_judges_a_deleted_head_by_the_shadow_where_a_row_may_be_hidden(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Fails when `documents_on_hold` counts, for a caller who may not read every row of
    the namespace and its derived shadow, a held tombstone a labelled write left under the
    namespace without the shadow's judgement of a deleted head (`deleted_heads`), or asks
    for that judgement where the caller reads every row, or for a request with no caller,
    which has no reader to hide a row from."""
    scope, judged = _SHADOW_READERS[reader]
    loaded = dataclasses.replace(scope, loaded={naming.shadow_of(NS): frozenset({3, 7})})
    asked: list[bool] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope if reader == "no caller" else loaded

    async def counts(org: str, namespace: str, **kw: Any) -> dict[str, int]:
        asked.append(kw["deleted_heads"])
        return {"source:a": 31}

    caller = None if reader == "no caller" else SimpleNamespace(org=ORG)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(store, "on_hold_by_source", counts)
    monkeypatch.setattr(auth_context, "current_auth", lambda: caller)
    entries = [SimpleNamespace(name="a")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert (asked, entries[0].documents_on_hold) == ([judged], 31)


def test_an_unread_deferred_count_is_left_out(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, namespaces: list[str]) -> dict[tuple[str, str, str], int]:
        raise ConnectionError

    monkeypatch.setattr(store, "deferred_counts", down)
    entries = [SimpleNamespace(name="a")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert entries[0].on_hold is True and entries[0].deferred_deletions is None


def test_an_unread_count_is_left_out_not_zero(
    held: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, namespace: str, **_: Any) -> dict[str, int]:
        raise ConnectionError

    monkeypatch.setattr(store, "on_hold_by_source", down)
    entries = [SimpleNamespace(name="a")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert entries[0].on_hold is True and entries[0].documents_on_hold is None


def test_the_wire_leaves_out_fields_nobody_set() -> None:
    doc = KnowledgeSourceDocument(
        source_uri="docs://a/1", title="A", source_revision="r1", ingested_at="2026-12-03"
    )
    assert "on_hold" not in doc.model_dump() and "hold_ids" not in doc.model_dump()
    doc.on_hold, doc.hold_ids = True, ["H-7"]
    assert doc.model_dump()["hold_ids"] == ["H-7"]
    get = KnowledgeGetOutput(found=False, source_uri="docs://a/1")
    assert "on_hold" not in get.model_dump() and "hold_ids" not in get.model_dump()
    get.on_hold, get.hold_ids = False, []
    assert get.model_dump()["on_hold"] is False


def _listed(*fields: str) -> list[dict[str, Any]]:
    """The dumped rows of a list page that names `fields`: a document a hold covers and
    one no hold covers, their hold fields set once each row's projection is fixed, as
    both list paths set them."""
    rows = [
        _KnowledgeListEntry(
            namespace=NS,
            source_uri=uri,
            title="A",
            tags=tags,
            ingested_at=datetime(2026, 12, 3),
            chunk_count=1,
            superseded=False,
        )
        for uri, tags in (("docs://a/1", ["source:a"]), ("docs://c/1", []))
    ]
    document_reads.projected(rows, list(fields))
    asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    return [r.model_dump() for r in rows]


def test_a_held_row_carries_its_hold_fields_whatever_fields_names(held: HoldsWorld) -> None:
    covered, free = _listed("title")
    assert covered == {
        "namespace": NS,
        "source_uri": "docs://a/1",
        "title": "A",
        "on_hold": True,
        "hold_ids": ["H-7"],
    }
    assert free == {"namespace": NS, "source_uri": "docs://c/1", "title": "A"}


def test_a_projected_row_of_anyone_else_carries_no_hold_field(held: HoldsWorld) -> None:
    held.admin = False
    assert _listed("title") == [
        {"namespace": NS, "source_uri": uri, "title": "A"} for uri in ("docs://a/1", "docs://c/1")
    ]


def test_a_named_hold_field_answers_for_a_document_no_hold_covers(held: HoldsWorld) -> None:
    covered, free = _listed("on_hold")
    assert (covered["on_hold"], covered["hold_ids"]) == (True, ["H-7"])
    assert free == {"namespace": NS, "source_uri": "docs://c/1", "on_hold": False}


# ============================================================
# A read narrowed to an audience
# ============================================================

GROUP = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))
# A person reading for themselves: the audience is the person the request reads as.
PERSON = reach.Reach(
    org=ORG, person="u1", audience=reach.Audience("user", name="u1", sent="user:u1")
)


def _narrowed() -> AbstractContextManager[None]:
    """A request whose answer is narrowed to the group `g`."""
    return reach.bound(GROUP)


@pytest.fixture
def asked(held: HoldsWorld, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespaces the gate was asked the admin role on, which it answers as `held`
    does: admin."""
    seen: list[str] = []

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        seen.append(ns)
        return await held.row_reach(org, ns, role)

    monkeypatch.setattr(authz, "row_reach", row_reach)
    return seen


def _unread(held: HoldsWorld, asked: list[str]) -> bool:
    """Whether the read asked the gate nothing and sent no statement."""
    return (asked, held.statements, held.active_reads) == ([], [], [])


def test_a_get_narrowed_to_an_audience_answers_no_hold_field(
    held: HoldsWorld, asked: list[str]
) -> None:
    """Fails when a document read narrowed to an audience answers `on_hold` or `hold_ids`,
    or asks the gate or reads the holds to leave them out."""
    got = KnowledgeGetOutput(found=True, source_uri="docs://b/1", tags=["source:b"])
    with _narrowed():
        asyncio.run(legal_holds.fill_document_rows(ORG, [got], namespace=NS))
    assert "on_hold" not in got.model_dump() and "hold_ids" not in got.model_dump()
    assert _unread(held, asked)


@pytest.mark.parametrize("fields", [(), ("title",)])
def test_a_list_page_narrowed_to_an_audience_carries_no_hold_field(
    held: HoldsWorld, asked: list[str], fields: tuple[str, ...]
) -> None:
    """Fails when a list page narrowed to an audience answers a held set, or when a held
    document's row carries a hold field: with `fields` it carries exactly those named."""
    with _narrowed():
        assert asyncio.run(legal_holds.admin_held_sets(ORG, [NS, "other"])) == {}
        rows = _listed(*fields)
    assert [r["source_uri"] for r in rows] == ["docs://a/1", "docs://c/1"]
    assert all("on_hold" not in r and "hold_ids" not in r for r in rows)
    if fields:
        assert rows[0] == {"namespace": NS, "source_uri": "docs://a/1", "title": "A"}
    assert _unread(held, asked)


def test_a_source_list_narrowed_to_an_audience_answers_no_hold_field(
    held: HoldsWorld, asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source read narrowed to an audience answers `on_hold`, `hold_ids`,
    `documents_on_hold` or `deferred_deletions`, or reads a hold count to leave it out."""

    async def counts(org: str, namespace: str, **_: Any) -> dict[str, int]:
        held.statements.append("on_hold_by_source")
        return {"source:a": 31}

    monkeypatch.setattr(store, "on_hold_by_source", counts)
    held.defer("docs://a/1", "a", "retention")
    entries = [SimpleNamespace(name="a")]
    with _narrowed():
        assert asyncio.run(legal_holds.fill_sources(ORG, NS, entries)) is None
    assert vars(entries[0]) == {"name": "a"}
    assert _unread(held, asked)


def test_a_source_inspect_narrowed_to_an_audience_answers_no_hold_field_of_its_documents(
    held: HoldsWorld, asked: list[str]
) -> None:
    """Fails when the documents of a source read narrowed to an audience carry `on_hold`
    or `hold_ids`: they take the held set the source's own fields were answered from."""
    with _narrowed():
        answered = asyncio.run(legal_holds.fill_sources(ORG, NS, [SimpleNamespace(name="a")]))
    doc = KnowledgeSourceDocument(source_uri="docs://a/1", title="A")
    doc.on_hold, doc.hold_ids = legal_holds.document_hold_fields(
        answered, doc.source_uri, ["source:a"]
    )
    assert (doc.on_hold, doc.hold_ids) == (None, None)
    assert "on_hold" not in doc.model_dump() and "hold_ids" not in doc.model_dump()
    assert _unread(held, asked)


@pytest.mark.parametrize(
    ("bound", "answered"),
    [
        (reach.Reach(org=ORG), (True, ["H-7"])),
        (PERSON, (True, ["H-7"])),
        # A bot acting for the person by attribution reads under its own roles, so the
        # person's own audience narrows it too.
        (dataclasses.replace(PERSON, mode="attribution"), (None, None)),
    ],
)
def test_a_read_for_the_caller_alone_or_the_reading_person_answers_them(
    held: HoldsWorld, bound: reach.Reach, answered: tuple[bool | None, list[str] | None]
) -> None:
    """Fails when a request for the caller alone, or one whose audience is the person it
    reads as, answers an admin no hold field, or when a request that acts for that person
    by attribution answers one."""
    rows = _rows()
    with reach.bound(bound):
        asyncio.run(legal_holds.fill_document_rows(ORG, rows))
    assert (rows[0].on_hold, rows[0].hold_ids) == answered
