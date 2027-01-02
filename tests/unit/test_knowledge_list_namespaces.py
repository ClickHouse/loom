"""knowledge.list over several namespaces: the cursor of each form, and the read check."""

from __future__ import annotations

import base64
from datetime import datetime
from typing import Any

import pydantic
import pytest

from server.auth import authz
from server.core.cursors import seal_bound
from server.core.errors import AuthInsufficientError, CursorInvalidError
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.app import document_reads
from server.knowledge.store import documents as documents_repo
from tests.unit.principals import acting_as, principal

AT = datetime(2026, 5, 17, 12, 0, 0)
# The digest of a list's filters when it sends none (`_cursor_filters`).
NO_FILTERS = document_reads._cursor_filters(KnowledgeListInput(org="o", namespace="a"))


def _row(namespace: str, uri: str) -> Any:
    return {"ingested_at": AT, "dated_at": AT, "namespace": namespace, "source_uri": uri}


def test_a_list_names_at_most_a_hundred_namespaces() -> None:
    KnowledgeListInput(org="acme", namespace="ns", namespaces=[f"n{i}" for i in range(100)])
    with pytest.raises(pydantic.ValidationError):
        KnowledgeListInput(org="acme", namespace="ns", namespaces=[f"n{i}" for i in range(101)])


def _decoded(cursor: str) -> bytes:
    return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))


@pytest.mark.parametrize(
    ("namespaces", "order", "repo_id"),
    [
        (["payroll"], "ingested", ""),
        (["payroll", "team"], "ingested", ""),
        (["payroll"], "recent", ""),
        (["payroll"], "ingested", "r1"),
        (["payroll"], "stale_since", ""),
    ],
)
def test_no_list_cursor_decodes_to_the_row_it_continues_after(
    namespaces: list[str], order: str, repo_id: str
) -> None:
    """A list's cursor in each form: one namespace or several, by write time or by date,
    bound to a repository, and the stale list's. Fails when it can be read for the time,
    namespace or address of the row it continues after, which can be a copy or a document
    its caller is not served, or when it does not read back to that row's place."""
    uri = "doc://salary-review"
    if order == "stale_since":
        cursor = document_reads._stale_cursor(
            (True, AT, "payroll", uri), "acme", namespaces, "", filters=NO_FILTERS
        )
        back: Any = document_reads._stale_position(
            cursor, "acme", namespaces, "", filters=NO_FILTERS
        )
        assert back == (True, AT, "payroll", uri)
    else:
        row: Any = {"ingested_at": AT, "dated_at": AT, "namespace": "payroll", "source_uri": uri}
        cursor = document_reads._list_cursor(
            row, "acme", namespaces, order, repo_id, filters=NO_FILTERS
        )
        back = document_reads._list_position(
            cursor, "acme", namespaces, order, repo_id, filters=NO_FILTERS
        )
        assert back == (AT, "payroll", uri)
    text = _decoded(cursor)
    for told in (uri, "salary", "payroll", AT.isoformat(), f"{AT:%Y-%m-%d}"):
        assert told.encode() not in text


def test_several_namespaces_read_back_their_own_cursor() -> None:
    cursor = document_reads._list_cursor(
        _row("b", "doc://a"), "acme", ["a", "b"], filters=NO_FILTERS
    )
    # The namespaces' order does not matter, only which they are.
    assert document_reads._list_position(cursor, "acme", ["b", "a"], filters=NO_FILTERS) == (
        AT,
        "b",
        "doc://a",
    )


@pytest.mark.parametrize(
    ("org", "asked"),
    [("acme", ["a", "c"]), ("other", ["a", "b"]), ("acme", ["a"])],
)
def test_a_several_namespace_cursor_is_refused_elsewhere(org: str, asked: list[str]) -> None:
    cursor = document_reads._list_cursor(
        _row("b", "doc://a"), "acme", ["a", "b"], filters=NO_FILTERS
    )
    with pytest.raises(CursorInvalidError):
        document_reads._list_position(cursor, org, asked, filters=NO_FILTERS)


@pytest.mark.parametrize(("org", "asked"), [("acme", ["b"]), ("other", ["a"])])
def test_a_one_namespace_cursor_is_refused_elsewhere(org: str, asked: list[str]) -> None:
    """Fails when the cursor of a list of one namespace reads back for another namespace
    or org, as a position there."""
    cursor = document_reads._list_cursor(_row("a", "doc://a"), "acme", ["a"], filters=NO_FILTERS)
    with pytest.raises(CursorInvalidError):
        document_reads._list_position(cursor, org, asked, filters=NO_FILTERS)


def test_a_one_namespace_cursor_is_refused_for_several() -> None:
    cursor = document_reads._list_cursor(_row("a", "doc://a"), "acme", ["a"], filters=NO_FILTERS)
    with pytest.raises(CursorInvalidError):
        document_reads._list_position(cursor, "acme", ["a", "b"], filters=NO_FILTERS)


@pytest.mark.parametrize("namespaces", [["a"], ["a", "b"]])
@pytest.mark.parametrize("cursor", ["not base64!", "w6k="])
def test_a_cursor_it_did_not_issue_is_refused(namespaces: list[str], cursor: str) -> None:
    with pytest.raises(CursorInvalidError):
        document_reads._list_position(cursor, "acme", namespaces, filters=NO_FILTERS)


@pytest.mark.parametrize("namespaces", [["a"], ["a", "b"]])
def test_a_cursor_with_a_byte_changed_is_refused(namespaces: list[str]) -> None:
    good = document_reads._list_cursor(_row("a", "doc://a"), "acme", namespaces, filters=NO_FILTERS)
    raw = bytearray(_decoded(good))
    raw[len(raw) // 2] ^= 1
    tampered = base64.urlsafe_b64encode(bytes(raw)).decode()
    with pytest.raises(CursorInvalidError):
        document_reads._list_position(tampered, "acme", namespaces, filters=NO_FILTERS)


@pytest.mark.parametrize(
    ("purpose", "position"),
    [
        ("audit-page-cursor", [AT.isoformat(), "a", "doc://a"]),
        ("knowledge-list-cursor", {"at": AT.isoformat()}),
        ("knowledge-list-cursor", [AT.isoformat(), "a"]),
        ("knowledge-list-cursor", [7, "a", "doc://a"]),
    ],
)
def test_a_cursor_sealed_for_another_purpose_or_shape_is_refused(
    purpose: str, position: Any
) -> None:
    """Fails when a cursor another op sealed under the list's scope reads back as a
    position of the list, or when a sealed value of another shape fails the request
    rather than being refused as a cursor not issued (422)."""
    scope = document_reads._cursor_scope("acme", ["a", "b"], "ingested")
    with pytest.raises(CursorInvalidError):
        document_reads._list_position(
            seal_bound(purpose, scope, position, NO_FILTERS), "acme", ["a", "b"], filters=NO_FILTERS
        )


def _filters(**fields: Any) -> str:
    return document_reads._cursor_filters(KnowledgeListInput(org="acme", namespace="a", **fields))


@pytest.mark.parametrize("order", ["ingested", "recent", "stale_since"])
def test_a_cursor_reads_back_only_with_the_filters_it_was_answered_with(order: str) -> None:
    """A list by `uri_prefix` and tag: its cursor reads back with the same filters, sent in
    any order and with another page size or fields, and is refused CURSOR_INVALID with a
    filter removed, changed or added. Fails when a cursor cut where a filtered page ended,
    which can be a copy its caller lost, pages a list it was not answered for."""
    asked = {"uri_prefix": ["hr/", "ops/"], "tags": ["b", "a"]}
    filters = _filters(**asked)
    same = _filters(uri_prefix=["ops/", "hr/"], tags=["a", "b"], limit=7, fields=["title"])
    assert same == filters
    if order == "stale_since":
        cursor = document_reads._stale_cursor(
            (False, AT, "a", "hr/x"), "acme", ["a"], "", filters=filters
        )
        assert document_reads._stale_position(cursor, "acme", ["a"], "", filters=same)
    else:
        cursor = document_reads._list_cursor(
            _row("a", "hr/x"), "acme", ["a"], order, filters=filters
        )
        assert document_reads._list_position(cursor, "acme", ["a"], order, filters=same)
    for other in (
        _filters(tags=["a", "b"]),
        _filters(uri_prefix=["hr/"], tags=["a", "b"]),
        _filters(**asked, include_superseded=True),
        NO_FILTERS,
    ):
        with pytest.raises(CursorInvalidError) as refused:
            if order == "stale_since":
                document_reads._stale_position(cursor, "acme", ["a"], "", filters=other)
            else:
                document_reads._list_position(cursor, "acme", ["a"], order, filters=other)
        assert refused.value.code == "CURSOR_INVALID"


@pytest.mark.parametrize("order", ["ingested", "recent", "stale_since"])
def test_a_cursor_reads_back_only_for_the_principal_it_answered(order: str) -> None:
    """The cursor answered to one principal of the namespaces is refused CURSOR_INVALID for
    another with the same reach and filters, and for a call with no token. Fails when a
    cursor handed on, in a shared transcript or a reply's `cut.next`, pages the list of
    another principal from where the first one's page was cut."""
    ann = principal("viewer", namespaces=("a",), subject="user:ann", org="acme")
    bob = principal("viewer", namespaces=("a",), subject="user:bob", org="acme")

    def sealed() -> str:
        if order == "stale_since":
            return document_reads._stale_cursor(
                (False, AT, "a", "hr/x"), "acme", ["a"], "", filters=NO_FILTERS
            )
        return document_reads._list_cursor(
            _row("a", "hr/x"), "acme", ["a"], order, filters=NO_FILTERS
        )

    def read(cursor: str) -> Any:
        if order == "stale_since":
            return document_reads._stale_position(cursor, "acme", ["a"], "", filters=NO_FILTERS)
        return document_reads._list_position(cursor, "acme", ["a"], order, filters=NO_FILTERS)

    with acting_as(ann):
        cursor = sealed()
        assert read(cursor)
    for other in (bob, None):
        with acting_as(other), pytest.raises(CursorInvalidError) as refused:
            read(cursor)
        assert refused.value.code == "CURSOR_INVALID"


async def test_knowledge_list_refuses_a_namespace_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check(auth: Any, role: Any, *, org: str, namespace: str, **_: Any) -> None:
        raise PermissionError(f"cannot access the collection {org}/{namespace}")

    monkeypatch.setattr(authz, "check_authorized", check)
    with pytest.raises(AuthInsufficientError):
        await document_reads.handle_knowledge_list(
            KnowledgeListInput(org="acme", namespace="a", namespaces=["col-secret"])
        )


async def test_each_row_names_its_namespace_whatever_fields_are_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def page(org: str, namespaces: list[str], **_: Any) -> list[dict[str, Any]]:
        return [
            {
                "namespace": "b",
                "source_uri": "doc://a",
                "title": "A",
                "source_class": "asserted",
                "tags": [],
                "ingested_at": AT,
                "chunk_count": 1,
                "superseded_at": None,
                "version": 1,
                "content_sha256": "",
            }
        ]

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *names]

    monkeypatch.setattr(documents_repo, "list_with_chunk_counts", page)
    monkeypatch.setattr(document_reads, "readable_namespaces", named)
    out = await document_reads.handle_knowledge_list(
        KnowledgeListInput(org="acme", namespace="a", namespaces=["b"], fields=["title"])
    )
    [row] = out.model_dump(mode="json")["rows"]
    # Where the text is changed, and its class, ride whatever `fields` names.
    assert row == {
        "namespace": "b",
        "source_uri": "doc://a",
        "title": "A",
        "source_class": "asserted",
        "text_owner": row["text_owner"],
    }
    assert row["text_owner"]["kind"] == "loom"
