"""`governance.labelled_list`: each view's role and refusal, the namespaces view that names
no namespace the caller does not read and counts what waits in a fixed number of
statements, titles only for rows the caller reads whole and ids that never name a row's
content, cited items cut to the caller's reads, read from the page's oldest version and
then from the first write of what a row not found there holds, at most 90 days back, and
kept apart for one document address in two targets, removal entries lapsed in each row's
own target, a declared row's droppable namespaces, a cursor bound to its list, and a
document's title, in the lists and in a declassification's dry run, answered as a read of
the document serves it where a field class is hidden from the request."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import namespace_labels, reach, sharing
from server.auth.context import caller_in, current_auth
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts, ReviewNames
from server.core import label_scope, naming, per_item_scope
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    CursorFiltersChangedError,
    CursorInvalidError,
)
from server.core.field_classes import MASKED, Declaration, Held, OrgClasses
from server.core.label_scope import LabelScope, SummaryEntry
from server.knowledge.app import copy_freshness, field_masking
from server.knowledge.store import field_classes as field_values
from server.memory.api.models_declassify import (
    CURSOR_MAX_CHARS,
    LISTS_DAYS_MAX,
    GovernanceDeclassifyInput,
    GovernanceLabelledListInput,
)
from server.memory.app import declassify, declassify_places, labelled_list
from server.memory.store import declassify as store
from server.operations.base import Role
from tests.unit._field_class_world import classed_world, parties_world
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.item_link_rows import insert_sql
from tests.unit.principals import acting_as, principal

HANDLE = labelled_list.handle_governance_labelled_list.__wrapped__  # type: ignore[attr-defined]
# The read of a declared page's heads, which a test runs on clickhouse-local.
_REAL_WRITE_HEADS = store.write_heads
DECLASSIFY = declassify.handle_governance_declassify.__wrapped__  # type: ignore[attr-defined]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "reach": {},
        "roles": {},
        "names": ReviewNames(),
        "scope": LabelScope(targets=("team",)),
        # The (namespace, address) pairs a read leaves out (`copy_freshness`): none unless a
        # test says so; and the pairs of each `kept_at` call.
        "withheld": set(),
        "kept_at": [],
    }

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return state["reach"].get((ns, role), False)

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {
            n: NamespaceLabelFacts(declassify_role=state["roles"].get(n, "admin")) for n in names
        }

    async def review_names(org: str) -> ReviewNames:
        return state["names"]

    async def lapsed_targets(org: str) -> frozenset[str]:
        return frozenset()

    async def scope(org: str, targets: Any) -> LabelScope:
        return state["scope"]

    def no_client() -> Any:
        raise AssertionError("no statement expected")

    for module in (labelled_list, declassify):
        monkeypatch.setattr(module.authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "settings_of", facts)
    monkeypatch.setattr(namespace_labels, "review_names", review_names)
    monkeypatch.setattr(namespace_labels, "lapsed_targets", lapsed_targets)
    monkeypatch.setattr(label_scope, "scope", scope)

    async def groups_of(org: str, subject: str) -> list[str]:
        return list(state.get("groups", []))

    monkeypatch.setattr(labelled_list, "refuse_bots", lambda: None)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    monkeypatch.setattr(declassify, "current_auth", lambda: type("A", (), {"subject": "ana"})())
    monkeypatch.setattr(declassify, "caller_in", lambda _org: "ana")
    monkeypatch.setattr(store.ch, "get_client", no_client)

    async def hidden(org: str, namespace: str, uri: str, **kw: Any) -> bool:
        raise AssertionError("a list decides its documents' addresses at once (kept_at)")

    async def kept_at(org: str, pairs: Any, **kw: Any) -> list[tuple[str, str]]:
        state["kept_at"].append(list(pairs))
        return [pair for pair in pairs if pair not in state["withheld"]]

    monkeypatch.setattr(copy_freshness, "hidden", hidden)
    monkeypatch.setattr(copy_freshness, "kept_at", kept_at)
    return state


def _list(view: str, namespace: str = "legal", **fields: Any) -> GovernanceLabelledListInput:
    return GovernanceLabelledListInput(org="acme", namespace=namespace, view=view, **fields)


@pytest.mark.parametrize(
    ("view", "text"),
    [
        ("rows", "Labelled outputs of 'legal' need its declassify role."),
        ("removal_lapsed", "Labelled outputs of 'legal' need its declassify role."),
        (
            "target_counts",
            "Labelled outputs of 'legal' need admin or the declassify role on 'legal'.",
        ),
        (
            "declared_complete",
            "Labelled outputs of 'legal' need admin or the declassify role on 'legal'.",
        ),
        (
            "external_content",
            "Labelled outputs of 'legal' need admin or the declassify role on 'legal'.",
        ),
    ],
)
async def test_each_view_refuses_a_caller_without_its_role(
    world: dict[str, Any], view: str, text: str
) -> None:
    world["reach"][("legal", Role.VIEWER)] = True
    with pytest.raises(AuthInsufficientError) as e:
        await HANDLE(_list(view))
    assert e.value.message == text


async def test_the_namespaces_view_names_only_what_the_caller_answers_for(
    world: dict[str, Any],
) -> None:
    world["names"] = ReviewNames(
        label_namespaces=frozenset({"legal", "hr"}), shadowed=frozenset({"team", "ops"})
    )
    for ns in ("legal", "team", "mine"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    world["reach"][("team", Role.ADMIN)] = True
    world["roles"]["mine"] = "group:none"
    out = await HANDLE(_list("namespaces", namespace="mine"))
    assert [(n.namespace, n.role, n.pending) for n in out.namespaces] == [
        ("legal", "declassify", 0),
        ("team", "target_admin", None),
    ]


async def test_a_target_with_only_unlabelled_writes_is_listed_when_named(
    world: dict[str, Any],
) -> None:
    world["reach"][("plain", Role.VIEWER)] = True
    out = await HANDLE(_list("namespaces", namespace="plain"))
    assert out.namespaces == []
    world["roles"]["plain"] = "group:reviewers"
    world["groups"] = ["group:reviewers"]
    out = await HANDLE(_list("namespaces", namespace="plain"))
    assert [(n.namespace, n.role) for n in out.namespaces] == [("plain", "target_declassify")]
    world["reach"][("plain", Role.ADMIN)] = True
    out = await HANDLE(_list("namespaces", namespace="plain"))
    assert [(n.namespace, n.role) for n in out.namespaces] == [("plain", "target_admin")]
    assert (await HANDLE(_list("namespaces", namespace="other"))).namespaces == []


def _head(table: str, namespace: str, key: str, title: str, *entries: str) -> store.Head:
    return store.Head(
        table=table,
        namespace=namespace,
        item_key=key,
        title=title,
        version=3,
        revision=2,
        label_set_id=0,
        input_namespaces=entries,
        reach_removed=(),
    )


def _row(i: int, entries: tuple[str, ...], set_id: int) -> store.Selected:
    return store.Selected(
        table="loom.memory",
        key=("team~derived", "-", "-", "-", f"k{i}"),
        version=1,
        id=f"m{i}",
        title=f"title {i}",
        input_namespaces=entries,
        reach_removed=(),
        label_set_id=set_id,
        run="r1",
        writer="ana",
        written_at=datetime(2026, 1, 2, 0, 0, i),
        first_written_at=datetime(2026, 1, 1),
    )


async def test_rows_name_what_the_caller_reads_and_count_the_rest(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for ns in ("legal", "team", "cited"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    world["scope"] = LabelScope(targets=("team",), shadows={"team~derived": (1,)})
    rows = [_row(1, ("legal#0",), 1), _row(2, ("legal#0", "hr#0"), 2)]
    reads: list[str] = []

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        return {"team~derived": {1: ("legal#0",), 2: ("hr#0", "legal#0")}}, False

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        reads.append("page")
        return rows

    async def cited(
        org: str, targets: Any, **kw: Any
    ) -> dict[tuple[str, str, str], tuple[str, ...]]:
        reads.append("cited")
        return {
            ("team", "m1", ""): (
                "memory:cited/known",
                "memory:secret/hidden",
                "knowledge:cited/kb://gone",
            )
        }

    async def heads(org: str, refs: Any, condition: str = "1", params: Any = None) -> Any:
        # One read per kind of the items the caller may read: the memory, then the document.
        reads.append(f"titles {'/'.join(sorted({kind for kind, _, _ in refs}))}")
        assert all(ns == "cited" for _, ns, _ in refs) and condition == "scoped"
        known = {("memory", "cited", "known"): _head("loom.memory", "cited", "known", "Known fact")}
        return {ref: head for ref, head in known.items() if ref in refs}

    async def where(params: Any, **kw: Any) -> str:
        return "scoped"

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited)
    monkeypatch.setattr(store, "heads", heads)
    monkeypatch.setattr(label_scope, "where", where)
    out = await HANDLE(_list("rows"))
    first, second = out.rows
    assert (first.title, first.label_namespaces, first.unreadable_namespaces) == (
        "title 1",
        ["legal"],
        0,
    )
    assert [(d.namespace, d.id, d.title) for d in first.derived_from] == [
        ("cited", "known", "Known fact")
    ]
    assert first.derived_from_unreadable == 2
    assert (second.title, second.label_namespaces, second.unreadable_namespaces) == (
        None,
        ["legal"],
        1,
    )
    assert reads == ["page", "cited", "titles memory", "titles knowledge"]


async def test_the_cited_read_starts_at_the_pages_oldest_version(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writes are read from the page's oldest version; a row whose write is not found
    there is read again from the first write of what it holds, never past the lists' 90
    days, and a page whose writes were all found, or whose oldest version is past those
    days, is read once."""
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    now = naive_utc_now()
    written = now - timedelta(days=2)
    found = [
        replace(
            _row(1, ("legal#0",), 1),
            written_at=written,
            first_written_at=now - timedelta(days=365),
        )
    ]
    writes: dict[tuple[str, str, str], tuple[str, ...]] = {}
    asked: list[tuple[datetime, set[str]]] = []

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        return {"team~derived": {1: ("legal#0",)}}, False

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        return found

    async def cited(org: str, targets: Any, **kw: Any) -> dict[Any, Any]:
        asked.append((kw["oldest"], set(kw["memory_ids"])))
        return dict(writes)

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited)
    await HANDLE(_list("rows"))
    bound = now - timedelta(days=LISTS_DAYS_MAX)
    (first, ids), (second, again) = asked
    assert (first, ids, again) == (written, {"m1"}, {"m1"})
    assert abs((second - bound).total_seconds()) < 60
    asked.clear()
    writes[("team", "m1", "")] = ()  # its write cited nothing
    await HANDLE(_list("rows"))
    assert [at for at, _ in asked] == [written]
    asked.clear()
    writes.clear()
    found[0] = replace(found[0], written_at=now - timedelta(days=200))
    await HANDLE(_list("rows"))
    ((at, _),) = asked
    assert abs((at - bound).total_seconds()) < 60


async def test_a_row_written_again_since_its_write_keeps_its_cited_items(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declassify of another namespace writes the row a version later than the
    `memory.set` audit row that holds its citations, and writes none of its own: the row
    still lists them, and no row of the page is older than that version."""
    for ns in ("legal", "team", "cited"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    now = naive_utc_now()
    set_at = now - timedelta(days=10)
    found = [
        replace(
            _row(1, ("legal#0",), 1),
            written_at=now - timedelta(days=1),
            first_written_at=set_at - timedelta(seconds=1),
        )
    ]

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        return {"team~derived": {1: ("legal#0",)}}, False

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        return found

    async def cited(org: str, targets: Any, **kw: Any) -> dict[Any, Any]:
        # The audit log holds the row's one `memory.set`, read from `oldest` on.
        reached = kw["oldest"] - timedelta(minutes=1) <= set_at
        return {("team", "m1", ""): ("memory:cited/known",)} if reached else {}

    async def heads(org: str, refs: Any, condition: str, params: Any) -> Any:
        return {("memory", "cited", "known"): _head("loom.memory", "cited", "known", "Known")}

    async def where(params: Any, **kw: Any) -> str:
        return "scoped"

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited)
    monkeypatch.setattr(store, "heads", heads)
    monkeypatch.setattr(label_scope, "where", where)
    (row,) = (await HANDLE(_list("rows"))).rows
    assert ([d.id for d in row.derived_from], row.derived_from_unreadable) == (["known"], 0)


def test_the_cursor_reads_back_only_for_the_list_that_made_it() -> None:
    """A cursor sent with another label namespace, view or filter would resume that list at
    this one's place and skip rows: it is refused, as is a cursor of the other shape."""
    asked = _list("rows")
    at = datetime(2026, 1, 2, 3, 4, 5)
    cursor = labelled_list._cursor(
        asked, labelled_list._ROW_AT, at, "loom.memory", "team~derived", "m1"
    )
    again = asked.model_copy(update={"cursor": cursor})
    assert labelled_list._after(again, labelled_list._ROW_AT) == (
        at,
        "loom.memory",
        "team~derived",
        "m1",
    )
    for other in (
        {"namespace": "hr"},
        {"view": "removal_lapsed"},
        {"since": datetime(2026, 1, 1)},
    ):
        with pytest.raises(CursorFiltersChangedError):
            labelled_list._after(again.model_copy(update=other), labelled_list._ROW_AT)
    with pytest.raises(CursorInvalidError):
        labelled_list._after(again, labelled_list._WRITE_AT)


def test_a_row_cursor_of_the_longest_names_fits_the_input_bound() -> None:
    longest = naming.shadow_of("n" * naming.NAMESPACE_MAX_LEN)
    at = datetime(2026, 1, 2, 3, 4, 5, 678000)
    cursor = labelled_list._cursor(
        _list("rows"), labelled_list._ROW_AT, at, "loom.working_memory", longest, "b" * 64
    )
    assert len(cursor) <= CURSOR_MAX_CHARS


async def test_external_content_groups_by_writer_and_day(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    world["reach"][("team", Role.VIEWER)] = True
    world["reach"][("team", Role.ADMIN)] = True

    async def external_counts(org: str, target: str, **kw: Any) -> list[Any]:
        return [("bot@example.com", date(2026, 1, 2), 1000)]

    monkeypatch.setattr(store, "external_counts", external_counts)
    out = await HANDLE(_list("external_content", namespace="team"))
    assert [(e.writer, e.day, e.writes) for e in out.external] == [
        ("bot@example.com", date(2026, 1, 2), 1000)
    ]


def _selected(table: str, key: tuple[str, ...], item_id: str, title: str) -> store.Selected:
    return store.Selected(
        table=table,
        key=key,
        version=1,
        id=item_id,
        title=title,
        input_namespaces=("legal#0", "hr#0"),
        reach_removed=(),
        label_set_id=2,
        run="r1",
        writer="",
        written_at=datetime(2026, 1, 2),
        first_written_at=datetime(2026, 1, 2),
    )


async def test_a_withheld_title_shows_neither_the_block_key_nor_the_address(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    found = [
        _selected(
            "loom.working_memory",
            ("team~derived", "bot", "-", "-", "r1", "secret-plan"),
            "b" * 64,
            "secret-plan",
        ),
        _selected("loom.documents", ("team~derived", "kb://acme/merger.md"), "d" * 64, "Merger"),
    ]

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        return {"team~derived": {2: ("hr#0", "legal#0")}}, False

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        return found

    async def cited(org: str, targets: Any, **kw: Any) -> dict[Any, Any]:
        # the address itself, read by its owner
        assert kw["uris"] == {("team", "kb://acme/merger.md")}
        return {}

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited)
    out = await HANDLE(_list("rows", limit=1))
    ((row,),) = (out.rows,)
    assert (row.kind, row.id, row.title, row.unreadable_namespaces) == (
        "working_memory",
        "b" * 64,
        None,
        1,
    )
    following = _list("rows", limit=1, cursor=out.next_cursor)
    cursor = labelled_list._after(following, labelled_list._ROW_AT)
    assert cursor is not None and cursor[1:] == ("loom.working_memory", "team~derived", "b" * 64)
    out = await HANDLE(_list("rows"))
    answer = out.model_dump_json()
    for content in ("secret-plan", "merger"):
        assert content not in answer
    assert [r.id for r in out.rows] == ["b" * 64, "d" * 64]


async def test_a_document_of_one_address_in_two_targets_shows_its_own_citations(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for ns in ("legal", "team", "ops", "cited"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    uri = "kb://acme/plan.md"
    # Both rows' id is the address the store answers (`store.ADDRESS_SQL`), one in every
    # target.
    address = hashlib.sha256(uri.encode()).hexdigest()
    found = [
        _selected("loom.documents", (shadow, uri), address, "Plan")
        for shadow in ("team~derived", "ops~derived")
    ]

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        sets = {2: ("hr#0", "legal#0")}
        return {"team~derived": sets, "ops~derived": sets}, False

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        return found

    async def cited(org: str, targets: Any, **kw: Any) -> dict[Any, tuple[str, ...]]:
        assert kw["uris"] == {("team", uri), ("ops", uri)}
        return {("team", "", uri): ("memory:cited/a",), ("ops", "", uri): ("memory:cited/b",)}

    async def heads(org: str, refs: Any, condition: str, params: Any) -> Any:
        return {
            ("memory", "cited", key): _head("loom.memory", "cited", key, key.upper())
            for _, _, key in refs
        }

    async def where(params: Any, **kw: Any) -> str:
        return "scoped"

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited)
    monkeypatch.setattr(store, "heads", heads)
    monkeypatch.setattr(label_scope, "where", where)
    out = await HANDLE(_list("rows"))
    assert [(r.target, r.id) for r in out.rows] == [("team", address), ("ops", address)]
    assert [[d.id for d in r.derived_from] for r in out.rows] == [["a"], ["b"]]


async def test_a_document_a_read_leaves_out_shows_no_title_and_is_cited_as_a_count(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document whose address a read leaves out (a copy past its connection's bound, a
    native source's document while its withhold applies) is listed with no title, as a row
    the caller does not read, and a cited one is counted and its head never read. The
    page's documents are decided in one read, and their cited ones in another."""
    for ns in ("legal", "team", "cited"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    world["scope"] = LabelScope(targets=("team",), shadows={"team~derived": (1,)})
    held, served = "kb://acme/held.md", "kb://acme/open.md"
    world["withheld"] |= {("team~derived", held), ("cited", "kb://acme/cited-held.md")}
    found = [
        replace(
            _selected("loom.documents", ("team~derived", uri), uri, title),
            input_namespaces=("legal#0",),
            label_set_id=1,
        )
        for uri, title in ((held, "Held"), (served, "Open"))
    ]
    asked: list[Any] = []

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        return {"team~derived": {1: ("legal#0",)}}, False

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        return found

    async def cited(org: str, targets: Any, **kw: Any) -> dict[Any, tuple[str, ...]]:
        return {
            ("team", "", served): (
                "knowledge:cited/kb://acme/cited-held.md",
                "knowledge:cited/kb://acme/cited-open.md",
            )
        }

    async def heads(org: str, refs: Any, condition: str, params: Any) -> Any:
        asked.extend(refs)
        key = "kb://acme/cited-open.md"
        return {("knowledge", "cited", key): _head("loom.documents", "cited", key, "Cited")}

    async def where(params: Any, **kw: Any) -> str:
        return "scoped"

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited)
    monkeypatch.setattr(store, "heads", heads)
    monkeypatch.setattr(label_scope, "where", where)
    out = await HANDLE(_list("rows"))
    left_out, listed = out.rows
    assert (left_out.id, left_out.title) == (held, None)
    assert (listed.id, listed.title) == (served, "Open")
    assert [(d.id, d.title) for d in listed.derived_from] == [("kb://acme/cited-open.md", "Cited")]
    assert listed.derived_from_unreadable == 1
    assert asked == [("knowledge", "cited", "kb://acme/cited-open.md")]
    assert "Held" not in out.model_dump_json()
    assert sorted(world["kept_at"]) == [
        [("cited", "kb://acme/cited-held.md"), ("cited", "kb://acme/cited-open.md")],
        [("team~derived", held), ("team~derived", served)],
    ]


async def test_removal_lapsed_holds_each_row_to_the_entries_lapsed_in_its_own_target(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revoke of everyone lapses `legal#0:everyone` in eng and in ops; a default label
    narrowed in eng alone lapses `legal#0:default_label` there and not in ops. Each
    target's rows are read for its own lapsed entries, a row shows each reason its own
    target gives, and a target the caller does not read leaves the other's listed."""
    for ns in ("legal", "eng", "ops"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    everyone, narrowed = "legal#0:everyone", "legal#0:default_label"
    entries = tuple(
        SummaryEntry(target=t, namespace="legal", incarnation=0, rule=rule)
        for t in ("eng", "ops")
        for rule in ("everyone", "default_label")
    )
    lapsed_in = {"eng": frozenset({everyone, narrowed}), "ops": frozenset({everyone})}
    reasons = {"everyone": "everyone_revoked", "default_label": "default_label_narrowed"}
    rows = [
        replace(
            _row(i, (), 0), key=(ns, "-", "-", "-", f"k{i}"), reach_removed=(everyone, narrowed)
        )
        for i, ns in ((1, "eng"), (2, "ops~derived"))
    ]
    read: list[store.Rows] = []

    async def entries_naming(org: str, names: Any) -> tuple[SummaryEntry, ...]:
        return entries

    async def primitives(org: str, names: Any) -> None:
        return None

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        read.append(r)
        return [row for row in rows if row.namespace in r.names]

    monkeypatch.setattr(namespace_labels, "entries_naming", entries_naming)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(label_scope, "grant_facts", lambda target, names, p: target)
    monkeypatch.setattr(label_scope, "lapsed", lambda rs, target: lapsed_in[target])
    monkeypatch.setattr(label_scope, "lapse_reason", lambda r, facts, p: reasons[r.rule])
    monkeypatch.setattr(store, "page", page)
    out = await HANDLE(_list("removal_lapsed"))
    assert read[0].lapsed == (
        ("eng", narrowed),
        ("eng", everyone),
        ("eng~derived", narrowed),
        ("eng~derived", everyone),
        ("ops", everyone),
        ("ops~derived", everyone),
    )
    assert [[(e.namespace, e.reason) for e in r.lapsed] for r in out.rows] == [
        [("legal", "default_label_narrowed"), ("legal", "everyone_revoked")],
        [("legal", "everyone_revoked")],
    ]
    world["reach"][("eng", Role.VIEWER)] = False
    out = await HANDLE(_list("removal_lapsed"))
    assert read[1].lapsed == (("ops", everyone), ("ops~derived", everyone))
    assert [(r.target, [e.reason for e in r.lapsed]) for r in out.rows] == [
        ("ops", ["everyone_revoked"])
    ]


async def test_the_namespaces_view_counts_what_waits_in_one_read_each(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    world["names"] = ReviewNames(
        label_namespaces=frozenset({"legal", "hr"}),
        shadowed=frozenset({"team"}),
        review=frozenset({"team", "ops"}),
    )
    for ns in ("legal", "hr", "team", "ops"):
        world["reach"][(ns, Role.VIEWER)] = True
        world["reach"][(ns, Role.ADMIN)] = True
    since = datetime(2026, 1, 2)
    calls: list[str] = []

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        calls.append("sets")
        assert entries == ["hr#0", "legal#0"]
        # The review targets' shadows alone.
        assert sorted(kw["shadows"]) == ["ops~derived", "team~derived"]
        return {
            "team~derived": {7: ("legal#0",), 8: ("hr#0", "legal#0")},
            "ops~derived": {9: ("hr#0",)},
        }, False

    async def waiting_runs(org: str, sets: Any) -> tuple[dict[Any, datetime], bool]:
        calls.append("waiting")
        assert sets == {"ops~derived": [9], "team~derived": [7, 8]}
        found = {
            ("team~derived", "r1", 7): since,
            ("team~derived", "r2", 8): since,
            ("ops~derived", "r3", 9): since,
        }
        return found, False

    async def declared_runs(org: str, targets: Any, **kw: Any) -> tuple[list[Any], bool]:
        calls.append("declared")
        assert sorted(targets) == ["ops", "team"]
        return [("team", "r4", since)], False

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "waiting_runs", waiting_runs)
    monkeypatch.setattr(store, "declared_runs", declared_runs)
    out = await HANDLE(_list("namespaces", namespace="team"))
    # A label namespace counts its runs of labelled rows, a target its runs of Declared
    # complete writes: the items each one's segments review, never the same item twice.
    assert [(n.namespace, n.role, n.pending) for n in out.namespaces] == [
        ("hr", "declassify", 2),
        ("legal", "declassify", 2),
        ("ops", "target_admin", 0),
        ("team", "target_admin", 1),
    ]
    assert calls == ["sets", "waiting", "declared"]


async def test_the_target_counts_count_the_shadow_sets_the_caller_does_not_read(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The counts read the sets the scope serves in the target's shadow as readable, and the
    lapsed entries it does not hold, in one read."""
    world["reach"][("team", Role.ADMIN)] = True
    world["scope"] = LabelScope(
        targets=("team",),
        shadows={"team~derived": (7, 9), "ops~derived": (8,)},
        unheld={"team": ("legal#0",)},
    )
    asked: list[tuple[str, list[int], tuple[str, ...]]] = []

    async def target_counts(
        org: str, target: str, *, readable: list[int], unheld: tuple[str, ...]
    ) -> tuple[int, int]:
        asked.append((target, readable, unheld))
        return 4, 2

    monkeypatch.setattr(store, "target_counts", target_counts)
    out = await HANDLE(_list("target_counts", namespace="team"))
    assert [(c.target, c.unreadable_rows, c.lapsed_rows) for c in out.counts] == [("team", 4, 2)]
    assert asked == [("team", [7, 9], ("legal#0",))]


async def test_a_declared_row_names_what_declassify_drops(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
        world["reach"][(ns, Role.ADMIN)] = True
    world["scope"] = LabelScope(targets=("team",), shadows={"team~derived": (7,)})
    at = datetime(2026, 1, 2)
    writes = [
        store.Declared(
            at, "knowledge.upsert", "bot", "", "", "kb://acme/plan.md", "a" * 64, "r1", ("hr",)
        ),
        store.Declared(at, "memory.set", "bot", "m1", "k1", "", "", "r1", ()),
    ]

    async def declared(org: str, target: str, declaration: str, **kw: Any) -> list[Any]:
        assert (target, declaration, kw["before"]) == ("team", "complete", None)
        return writes

    async def write_heads(org: str, target: str, *, memory_ids: Any, uris: Any) -> Any:
        # The memory by its own id, which names one row of its identity tuple; read under
        # no label condition and titled below under the caller's own scope.
        assert (target, memory_ids, uris) == ("team", {"m1"}, {"kb://acme/plan.md"})
        doc = _head("loom.documents", "team~derived", "kb://acme/plan.md", "Plan", "legal#0")
        memory = _head("loom.memory", "team~derived", "k1", "k1", "legal#0", "hr#0")
        return {
            "kb://acme/plan.md": replace(doc, label_set_id=7),
            "m1": replace(memory, label_set_id=8),
        }

    monkeypatch.setattr(store, "declared", declared)
    monkeypatch.setattr(store, "write_heads", write_heads)
    out = await HANDLE(_list("declared_complete", namespace="team"))
    doc, memory = out.declared
    assert (doc.kind, doc.id, doc.title, doc.declassifiable) == (
        "document",
        "a" * 64,
        "Plan",
        ["legal"],
    )
    assert (doc.excluded_namespaces, doc.excluded_unreadable) == ([], 1)
    assert (memory.kind, memory.id, memory.title, memory.declassifiable) == (
        "memory",
        "m1",
        None,
        ["legal"],
    )


# --- A document's title where a field class is hidden from the request -----------------

ONE, TWO, THREE, FOUR = (f"doc://made-up/{n}" for n in ("one", "two", "three", "four"))


def _declares(namespace: str) -> list[Declaration]:
    """The source `plans` of `namespace` classes the field `customer`."""
    return [Declaration(namespace, "customer", "customer_id", "facet:plans/customer")]


def _rows_page(
    monkeypatch: pytest.MonkeyPatch,
    found: Sequence[store.Selected],
    *,
    cited: Mapping[tuple[str, str, str], tuple[str, ...]] | None = None,
    heads: Mapping[tuple[str, str, str], store.Head] | None = None,
) -> None:
    """The stand-in reads of a `rows` page of `legal`: `found`, its rows of `team~derived`
    under the label sets 1 (`legal`) and 2 (`legal` and `hr`), what their writes `cited`,
    and the `heads` of the cited items."""

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        return {"team~derived": {1: ("legal#0",), 2: ("hr#0", "legal#0")}}, False

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        return list(found)

    async def cited_by(org: str, targets: Any, **kw: Any) -> dict[Any, tuple[str, ...]]:
        return dict(cited or {})

    async def live(org: str, refs: Any, condition: str, params: Any) -> dict[Any, store.Head]:
        return {ref: (heads or {})[ref] for ref in refs}

    async def where(params: Any, **kw: Any) -> str:
        return "scoped"

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited_by)
    monkeypatch.setattr(store, "heads", live)
    monkeypatch.setattr(label_scope, "where", where)


def _document(uri: str, title: str, *, read: bool = True) -> store.Selected:
    """A document row of `team~derived`, under the label set the caller reads or, with
    `read` False, the one that also names `hr`."""
    row = _selected(
        "loom.documents", ("team~derived", uri), hashlib.sha256(uri.encode()).hexdigest(), title
    )
    return replace(row, input_namespaces=("legal#0",), label_set_id=1) if read else row


def _holder(world: dict[str, Any], *reads: str) -> None:
    """The caller reads `reads`, administers `legal`, and reads the rows of `team~derived`
    under the label set 1."""
    for ns in reads:
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    world["scope"] = LabelScope(targets=("team",), shadows={"team~derived": (1,)})


async def test_a_cited_document_is_titled_as_a_read_of_it_serves_it(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the title of a cited document spells a value the document holds under a
    field class hidden from the request in the namespace that stores it; when a document
    that holds no such value, or a cited memory's key, reads `masked`; when the values are
    read for anything but the cited documents, or the masked title is not counted; or when
    a caller whose grant lists the class reads `masked` or pays a values read."""
    _holder(world, "legal", "team", "cited")
    classed = classed_world(monkeypatch, _declares("cited"))
    classed.value(ONE, "ACME-7", ns="cited")
    _rows_page(
        monkeypatch,
        [replace(_row(1, ("legal#0",), 1), title="k1")],
        cited={
            ("team", "m1", ""): (
                f"knowledge:cited/{ONE}",
                f"knowledge:cited/{TWO}",
                "memory:cited/ACME-7",
            )
        },
        heads={
            ("knowledge", "cited", ONE): _head("loom.documents", "cited", ONE, "Call with ACME-7"),
            ("knowledge", "cited", TWO): _head("loom.documents", "cited", TWO, "Notes on ACME-7"),
            ("memory", "cited", "ACME-7"): _head("loom.memory", "cited", "ACME-7", "ACME-7"),
        },
    )
    (row,) = (await HANDLE(_list("rows"))).rows
    assert row.title == "k1"
    assert [(d.kind, d.namespace, d.id, d.title) for d in row.derived_from] == [
        ("knowledge", "cited", ONE, f"Call with {MASKED}"),
        ("knowledge", "cited", TWO, "Notes on ACME-7"),
        ("memory", "cited", "ACME-7", "ACME-7"),
    ]
    assert [items for items, _, _ in classed.reads] == [[("cited", ONE), ("cited", TWO)]]
    assert classed.counted == [("customer_id", "list", 1)]

    classed.held["cited"] = Held(False, frozenset({"customer_id"}))
    (row,) = (await HANDLE(_list("rows"))).rows
    assert [d.title for d in row.derived_from] == ["Call with ACME-7", "Notes on ACME-7", "ACME-7"]
    assert len(classed.reads) == 1


async def test_a_listed_document_and_a_dry_runs_are_titled_as_a_read_of_them_serves_them(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a listed document's title, or a dry run's, spells a value the document
    holds under a hidden field class; when a title at the statements' bound keeps the part
    of a value it ends with, or a shorter one is masked as if it were cut; when a memory's
    key reads `masked`; or when the values are read for a document the caller is given no
    title of."""
    _holder(world, "legal", "team")
    classed = classed_world(monkeypatch, _declares("team"))
    for uri, value in ((ONE, "ACME-7"), (TWO, "ACME-7731"), (THREE, "ACME-7731"), (FOUR, "ACME-7")):
        classed.value(uri, value, ns="team~derived")
    at_bound = ("Minutes " * 24) + "of ACME-"  # 200 characters: it ends inside the value
    found = [
        _document(ONE, "Plan for ACME-7"),
        _document(TWO, at_bound),
        _document(THREE, "Notes on ACME"),
        _document(FOUR, "Budget for ACME-7", read=False),
        replace(
            _row(5, ("legal#0",), 1), key=("team~derived", "-", "-", "-", "ACME-7"), title="ACME-7"
        ),
    ]
    served = [f"Plan for {MASKED}", ("Minutes " * 24) + f"of {MASKED}", "Notes on ACME"]
    # One values read for the titles under the bound, one for the title at it.
    reads = [[("team~derived", ONE), ("team~derived", THREE)], [("team~derived", TWO)]]
    _rows_page(monkeypatch, found)

    out = await HANDLE(_list("rows"))
    assert [r.title for r in out.rows] == [*served, None, "ACME-7"]
    assert [items for items, _, _ in classed.reads] == reads
    assert classed.counted == [("customer_id", "list", 1)] * 2

    classed.reads.clear()
    titles, truncated, unreadable = await declassify._view("acme", found)
    assert [(t.kind, t.title) for t in titles] == [
        *(("document", title) for title in served),
        ("memory", "ACME-7"),
    ]
    assert truncated is False
    assert [(g.unreadable_namespaces, g.rows) for g in unreadable] == [(1, 1)]
    assert [items for items, _, _ in classed.reads] == reads


def test_a_title_reads_as_cut_from_the_statements_bound_in_characters() -> None:
    """Fails when a title a statement may have cut is masked as a whole value, or a
    shorter one as a cut text: the statements cut at 200 characters, whatever their
    bytes."""
    cut = declassify._cut_title
    assert [cut("x" * n) for n in (199, 200)] == [False, True]
    assert [cut("é" * n) for n in (199, 200)] == [False, True]


async def test_a_declared_document_is_titled_as_a_read_of_it_serves_it(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the title of a declared write's document spells a value the document
    holds under a hidden field class, or when anything else of the row moves."""
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
        world["reach"][(ns, Role.ADMIN)] = True
    world["scope"] = LabelScope(targets=("team",), shadows={"team~derived": (7,)})
    classed = classed_world(monkeypatch, _declares("team"))
    classed.value(ONE, "ACME-7", ns="team~derived")
    at = datetime(2026, 1, 2)
    writes = [
        store.Declared(at, "knowledge.upsert", "bot", "", "", ONE, "a" * 64, "r1", ("hr",)),
        store.Declared(at, "memory.set", "bot", "m1", "k1", "", "", "r1", ()),
    ]

    async def declared(org: str, target: str, declaration: str, **kw: Any) -> list[Any]:
        return writes

    async def write_heads(org: str, target: str, *, memory_ids: Any, uris: Any) -> Any:
        doc = _head("loom.documents", "team~derived", ONE, "Plan for ACME-7", "legal#0")
        memory = _head("loom.memory", "team~derived", "k1", "k1", "legal#0", "hr#0")
        return {ONE: replace(doc, label_set_id=7), "m1": replace(memory, label_set_id=8)}

    monkeypatch.setattr(store, "declared", declared)
    monkeypatch.setattr(store, "write_heads", write_heads)
    doc, memory = (await HANDLE(_list("declared_complete", namespace="team"))).declared
    assert (doc.kind, doc.id, doc.title, doc.declassifiable) == (
        "document",
        "a" * 64,
        f"Plan for {MASKED}",
        ["legal"],
    )
    assert (doc.excluded_namespaces, doc.excluded_unreadable) == ([], 1)
    assert (memory.kind, memory.id, memory.title, memory.declassifiable) == (
        "memory",
        "m1",
        None,
        ["legal"],
    )
    assert [items for items, _, _ in classed.reads] == [[("team~derived", ONE)]]


def _declared_page(
    monkeypatch: pytest.MonkeyPatch,
    writes: Sequence[store.Declared],
    heads: Mapping[str, store.Head],
) -> None:
    """The stand-in reads of a `declared_complete` page: its `writes`, and the `heads` of
    what they wrote."""

    async def declared(org: str, target: str, declaration: str, **kw: Any) -> list[store.Declared]:
        return list(writes)

    async def write_heads(org: str, target: str, **kw: Any) -> dict[str, store.Head]:
        return dict(heads)

    monkeypatch.setattr(store, "declared", declared)
    monkeypatch.setattr(store, "write_heads", write_heads)


def _confirms(monkeypatch: pytest.MonkeyPatch, rows: Sequence[store.Selected]) -> None:
    """The stand-in selection and writes of a declassification: it selects `rows`, and a
    confirm rewrites each and writes its audit row and its journal record."""

    async def select(org: str, target: str, selector: Any, **kw: Any) -> list[store.Selected]:
        return list(rows)

    async def written(*a: Any, **kw: Any) -> list[str]:
        return []

    async def place(org: str, target: str, row: Any, label: Any, landed: Any) -> None:
        landed()

    monkeypatch.setattr(declassify, "refuse_bots", lambda: None)
    monkeypatch.setattr(store, "select", select)
    monkeypatch.setattr(declassify.labels, "record_write", written)
    monkeypatch.setattr(declassify_places, "place", place)
    monkeypatch.setattr(declassify.audit, "emit", written)
    monkeypatch.setattr(declassify.governance_journal, "record", written)


async def test_a_page_whose_field_classes_cannot_be_read_serves_no_title(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list or a dry run that titles a document, a listed one, a cited one or
    a declared one, answers while the org's field classes cannot be read, or notes a row
    as read before it is refused; when a page that titles no document, or the
    `namespaces` view, is refused for them; or when a confirm, which answers no title, is
    refused."""
    _holder(world, "legal", "team", "cited")
    world["reach"][("team", Role.ADMIN)] = True
    world["names"] = ReviewNames(label_namespaces=frozenset({"legal"}))
    noted: list[store.Selected | store.Head] = []
    for module in (labelled_list, declassify):
        monkeypatch.setattr(module, "note_read", noted.append)

    async def unread(org: str) -> OrgClasses:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    refused = pytest.raises(field_masking.FieldClassesUnavailable)
    listed = _document(ONE, "Plan for ACME-7")
    known = {("memory", "cited", "known"): _head("loom.memory", "cited", "known", "Known fact")}
    # The row beside the document cites a memory the caller reads, which is not noted either.
    _rows_page(
        monkeypatch,
        [listed, _row(2, ("legal#0",), 1)],
        cited={("team", "m2", ""): ("memory:cited/known",)},
        heads=known,
    )
    with refused:
        await HANDLE(_list("rows"))
    assert noted == []
    with refused:
        await declassify._view("acme", [listed])
    assert noted == []
    # The rows' own titles are keys: the refusal comes from the read of the cited titles.
    _rows_page(
        monkeypatch,
        [_row(1, ("legal#0",), 1), _row(2, ("legal#0",), 1)],
        cited={
            ("team", "m1", ""): (f"knowledge:cited/{ONE}",),
            ("team", "m2", ""): ("memory:cited/known",),
        },
        heads={
            ("knowledge", "cited", ONE): _head("loom.documents", "cited", ONE, "Call with ACME-7"),
            **known,
        },
    )
    with refused:
        await HANDLE(_list("rows"))
    assert noted == []
    declared = _head("loom.documents", "team~derived", ONE, "Plan for ACME-7", "legal#0")
    _declared_page(
        monkeypatch,
        [
            store.Declared(
                datetime(2026, 1, 2), "knowledge.upsert", "bot", "", "", ONE, "a" * 64, "r1", ()
            )
        ],
        {ONE: replace(declared, label_set_id=1)},
    )
    with refused:
        await HANDLE(_list("declared_complete", namespace="team"))
    assert noted == []

    memory = _row(1, ("legal#0",), 1)
    _rows_page(monkeypatch, [memory])
    assert [r.title for r in (await HANDLE(_list("rows"))).rows] == ["title 1"]
    assert [t.title for t in (await declassify._view("acme", [memory]))[0]] == ["title 1"]
    assert noted == [memory, memory]
    names = (await HANDLE(_list("namespaces"))).namespaces
    assert [(n.namespace, n.role) for n in names] == [
        ("legal", "declassify"),
        ("legal", "target_admin"),
    ]

    # A confirm answers no title: it rewrites the document whose dry run is refused.
    selected = replace(listed, label_set_id=label_scope.label_identity(("legal#0",), 0))
    world["scope"] = LabelScope(
        targets=("team",), shadows={"team~derived": (selected.label_set_id,)}
    )
    _confirms(monkeypatch, [selected])

    def call(**fields: Any) -> GovernanceDeclassifyInput:
        return GovernanceDeclassifyInput(
            org="acme", namespace="team", run="r1", drop_namespaces=["legal"], **fields
        )

    with refused:
        await DECLASSIFY(call())
    preview = declassify.preview_hash(call(), ["legal#0"], [selected.hashed])
    out = await DECLASSIFY(call(dry_run=False, preview_sha256=preview))
    assert (out.count, out.declassified, out.titles) == (1, 1, [])
    assert noted == [memory, memory]


async def test_a_cited_document_is_titled_by_the_classes_every_party_of_the_request_reads(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person who administers every namespace of the page and signs in
    through a public client whose grant lists no class reads a cited document's title
    whole; when that person alone reads it `masked` or pays a values read; or when a
    request through a bot's delegation is admitted."""
    world["scope"] = LabelScope(targets=("team",), shadows={"team~derived": (1,)})
    parties_world(monkeypatch, _declares("cited"))
    monkeypatch.setattr(labelled_list, "refuse_bots", declassify.refuse_bots)
    monkeypatch.setattr(declassify, "current_auth", current_auth)
    monkeypatch.setattr(declassify, "caller_in", caller_in)
    asked: list[list[tuple[str, str]]] = []

    async def item_values(org: str, items: Any, pairs: Any, **kw: Any) -> list[Any]:
        asked.append(list(items))
        return [field_values.ItemValue("cited", ONE, "customer", "ACME-7", "keyword")]

    monkeypatch.setattr(field_values, "item_values", item_values)
    _rows_page(
        monkeypatch,
        [_row(1, ("legal#0",), 1)],
        cited={("team", "m1", ""): (f"knowledge:cited/{ONE}",)},
        heads={
            ("knowledge", "cited", ONE): _head("loom.documents", "cited", ONE, "Call with ACME-7")
        },
    )

    def u1(**fields: Any) -> AuthInfo:
        return principal(
            "admin",
            org="acme",
            namespaces=("legal", "team", "cited"),
            subject="u1",
            service_account=False,
            **fields,
        )

    async def cited_title(auth: AuthInfo) -> str | None:
        with acting_as(auth), reach.bound(reach.for_token(auth, "acme"), metered=False):
            (row,) = (await HANDLE(_list("rows"))).rows
        (item,) = row.derived_from
        return item.title

    assert await cited_title(u1()) == "Call with ACME-7"
    assert asked == []
    through = {"act": "sa:api", "creator": "u1", "reads_as_creator": True}
    assert await cited_title(u1(**through, credential_kind="public_client")) == (
        f"Call with {MASKED}"
    )
    assert asked == [[("cited", ONE)]]
    with pytest.raises(AuthInsufficientError) as refused:
        await cited_title(u1(**through, credential_kind="registered_bot"))
    assert refused.value.message == declassify.BOT_TEXT
    assert len(asked) == 1


# The caller, another writer, and the label set the caller reads on its own rows alone in
# each shadow it is read in.
ME, OTHER, OWN_SET = "sa:ana", "sa:ben", 7
# How the caller reads set 7 on its own rows alone: as a set read on those rows alone
# (`LabelScope.own_only`), or as a readable set that carries items, under per-item `own`
# (`LabelScope.per_item`, `Rows.OWN`).
OWN_ROWS = ["own_only", "per_item_own"]


def _own_rows_scope(kind: str, targets: tuple[str, ...], *shadows: str) -> LabelScope:
    """A scope of `targets` that reads set 7 of each of `shadows` on the caller's own rows
    alone, as `kind` says."""
    own = {s: frozenset({OWN_SET}) for s in shadows}
    if kind == "own_only":
        return LabelScope(targets=targets, own_only=own, own_actor=ME, loaded=own, org="acme")
    readable = {s: (OWN_SET,) for s in shadows}
    return LabelScope(
        targets=targets, shadows=readable, per_item=own, own_actor=ME, loaded=own, org="acme"
    )


async def _served(kind: str, view: str, namespace: str = "legal") -> Any:
    """The list's answer, the request serving per-item rows as `kind` reads them: its own
    alone under per-item `own`."""
    if kind == "own_only":
        return await HANDLE(_list(view, namespace=namespace))
    facts = per_item_scope.RequestFacts(
        op="governance.labelled_list", transport="http", own_actor=ME
    )
    own = per_item_scope.resolve(per_item_scope.CensusClass.READ, "own", facts)
    with per_item_scope.bound(own):
        return await HANDLE(_list(view, namespace=namespace))


def _own_rows_page(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """A `rows` page of `legal` under a scope that reads set 7 of each shadow on the
    caller's own rows alone: its rows of `team~derived` under set 7, the first written by
    the caller and the second by another writer, the first citing a memory of each writer
    stored in `cited~derived` under set 7, whose heads are read on clickhouse-local."""
    _holder(world, "legal", "team", "cited")
    world["scope"] = _own_rows_scope(kind, ("cited", "team"), "team~derived", "cited~derived")

    def head(key: str, actor: str) -> dict[str, Any]:
        return {
            "org": "acme", "namespace": "cited~derived", "agent": "a", "user_id": "-",
            "session_id": "-", "memory_key": key, "version": 2, "actor": actor,
            "label_set_id": OWN_SET, "input_namespaces": ["legal#0"],
        }  # fmt: skip

    rows = insert_sql("loom.memory", [head("mine", ME), head("theirs", OTHER)])
    local = LocalCH(ddl("memory"), rows)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    listed = [
        replace(_row(1, ("legal#0",), OWN_SET), writer=ME),
        replace(_row(2, ("legal#0",), OWN_SET), writer=OTHER),
    ]

    async def sets_naming(org: str, entries: Any, **kw: Any) -> tuple[dict[str, Any], bool]:
        return {"team~derived": {OWN_SET: ("legal#0",)}}, False

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        return listed

    async def cited(org: str, targets: Any, **kw: Any) -> dict[Any, tuple[str, ...]]:
        return {("team", "m1", ""): ("memory:cited/mine", "memory:cited/theirs")}

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("kind", OWN_ROWS)
async def test_a_listed_row_the_caller_wrote_under_a_set_read_on_its_own_rows_is_titled(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when a listed memory row is judged with no writer, which leaves out the row the
    caller wrote under a set it reads on its own rows alone, or titles another writer's row
    of that set."""
    _own_rows_page(world, monkeypatch, kind)
    first, second = (await _served(kind, "rows")).rows
    assert (first.title, second.title) == ("title 1", None)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("kind", OWN_ROWS)
async def test_a_cited_memory_the_caller_wrote_under_a_set_read_on_its_own_rows_is_named(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when the cited memories' heads are read under a condition that names no table,
    which counts the memory the caller wrote under a set it reads on its own rows alone as
    unread, or when another writer's memory of that set is named."""
    _own_rows_page(world, monkeypatch, kind)
    first, _ = (await _served(kind, "rows")).rows
    assert [(d.kind, d.namespace, d.id, d.title) for d in first.derived_from] == [
        ("memory", "cited", "mine", "mine")
    ]
    assert first.derived_from_unreadable == 1


@pytest.mark.parametrize("kind", OWN_ROWS)
async def test_a_lapsed_row_the_caller_wrote_under_a_set_read_on_its_own_rows_is_titled(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A `removal_lapsed` page of `legal` lists two rows of `ops~derived` under set 7, which
    the caller reads on its own rows alone, each carrying the lapsed `legal#0:everyone`: the
    row the caller wrote is titled, and another writer's row of that set is not. Fails when
    a listed row is judged with no writer, which leaves the caller's own row untitled."""
    for ns in ("legal", "ops"):
        world["reach"][(ns, Role.VIEWER)] = True
    world["reach"][("legal", Role.ADMIN)] = True
    world["scope"] = _own_rows_scope(kind, ("ops",), "ops~derived")
    everyone = "legal#0:everyone"
    entries = (SummaryEntry(target="ops", namespace="legal", incarnation=0, rule="everyone"),)
    rows = [
        replace(
            _row(i, ("legal#0",), OWN_SET),
            key=("ops~derived", "-", "-", "-", f"k{i}"),
            reach_removed=(everyone,),
            writer=writer,
        )
        for i, writer in ((1, ME), (2, OTHER))
    ]

    async def entries_naming(org: str, names: Any) -> tuple[SummaryEntry, ...]:
        return entries

    async def primitives(org: str, names: Any) -> None:
        return None

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        return rows

    monkeypatch.setattr(namespace_labels, "entries_naming", entries_naming)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(label_scope, "grant_facts", lambda target, names, p: target)
    monkeypatch.setattr(label_scope, "lapsed", lambda rs, target: frozenset({everyone}))
    monkeypatch.setattr(label_scope, "lapse_reason", lambda r, facts, p: "everyone_revoked")
    monkeypatch.setattr(store, "page", page)
    out = await _served(kind, "removal_lapsed")
    assert [(r.id, r.title) for r in out.rows] == [("m1", "title 1"), ("m2", None)]


async def test_a_listed_row_of_a_capped_shadow_is_judged_by_its_entries(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow whose label sets the loader could not read whole is judged by each row's
    entries (`LabelScope.capped`), as the cited items' condition judges it: a listed row of
    `legal` alone is titled, and one that also names `hr`, which the caller does not hold,
    is not. Fails when a listed row is judged without its entries, which leaves every row
    of a set the scope does not name untitled."""
    _holder(world, "legal", "team")
    admit = label_scope.AdmitContext(allowed=frozenset({"legal#0"}))
    world["scope"] = LabelScope(
        targets=("team",), capped=frozenset({"team~derived"}), admit=admit, org="acme"
    )
    legal, both = ("legal#0",), ("hr#0", "legal#0")
    _rows_page(
        monkeypatch,
        [
            _row(1, legal, label_scope.label_identity(list(legal), 0)),
            _row(2, both, label_scope.label_identity(list(both), 0)),
        ],
    )
    first, second = (await HANDLE(_list("rows"))).rows
    assert (first.title, second.title) == ("title 1", None)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("kind", OWN_ROWS)
async def test_a_declared_write_of_the_callers_own_row_of_a_set_read_on_its_own_rows_is_titled(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A `declared_complete` page whose writes' heads are read on clickhouse-local, under a
    scope that reads set 7 of `team~derived` on the caller's own rows alone: the memory the
    caller wrote there is titled, and another writer's memory of that set is not. Fails when
    a head is read without its writer, or judged with none, which leaves the caller's own
    row untitled too."""
    for ns in ("legal", "team"):
        world["reach"][(ns, Role.VIEWER)] = True
        world["reach"][(ns, Role.ADMIN)] = True
    world["scope"] = _own_rows_scope(kind, ("team",), "team~derived")
    mine, theirs = "00000000-0000-0000-0000-00000000000a", "00000000-0000-0000-0000-00000000000b"

    def head(memory_id: str, key: str, actor: str) -> dict[str, Any]:
        return {
            "org": "acme", "namespace": "team~derived", "agent": "a", "user_id": "-",
            "session_id": "-", "memory_key": key, "memory_id": memory_id, "version": 2,
            "actor": actor, "label_set_id": OWN_SET, "input_namespaces": ["legal#0"],
        }  # fmt: skip

    rows = insert_sql("loom.memory", [head(mine, "k-mine", ME), head(theirs, "k-theirs", OTHER)])
    local = LocalCH(ddl("memory"), rows)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    at = datetime(2026, 1, 2)
    writes = [
        store.Declared(at, "memory.set", ME, mine, "k-mine", "", "", "r1", ()),
        store.Declared(at, "memory.set", OTHER, theirs, "k-theirs", "", "", "r2", ()),
    ]
    _declared_page(monkeypatch, writes, {})
    # The heads are read on clickhouse-local, not stood in for.
    monkeypatch.setattr(store, "write_heads", _REAL_WRITE_HEADS)
    out = await _served(kind, "declared_complete", namespace="team")
    assert [(d.id, d.title) for d in out.declared] == [(mine, "k-mine"), (theirs, None)]
