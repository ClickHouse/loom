"""`governance.labelled_list`: each view's role and refusal, the namespaces view that names
no namespace the caller does not read and counts what waits in a fixed number of
statements, titles only for rows the caller reads whole and ids that never name a row's
content, cited items cut to the caller's reads, read from the page's oldest version and
then from the first write of what a row not found there holds, at most 90 days back, and
kept apart for one document address in two targets, removal entries lapsed in each row's
own target, a declared row's droppable namespaces, and a cursor bound to its list."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import namespace_labels, sharing
from server.auth.namespace_labels import NamespaceLabelFacts, ReviewNames
from server.core import label_scope, naming
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    CursorFiltersChangedError,
    CursorInvalidError,
)
from server.core.label_scope import LabelScope, SummaryEntry
from server.knowledge.app import copy_freshness
from server.memory.api.models_declassify import (
    CURSOR_MAX_CHARS,
    LISTS_DAYS_MAX,
    GovernanceLabelledListInput,
)
from server.memory.app import labelled_list
from server.memory.store import declassify as store
from server.operations.base import Role

HANDLE = labelled_list.handle_governance_labelled_list.__wrapped__  # type: ignore[attr-defined]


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

    from server.memory.app import declassify

    for module in (labelled_list, declassify):
        monkeypatch.setattr(module.authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "review_names", review_names)
    monkeypatch.setattr(namespace_labels, "lapsed_targets", lapsed_targets)
    monkeypatch.setattr(label_scope, "scope", scope)

    async def groups_of(org: str, subject: str) -> list[str]:
        return list(state.get("groups", []))

    monkeypatch.setattr(labelled_list, "refuse_bots", lambda: None)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    monkeypatch.setattr(declassify, "current_auth", lambda: type("A", (), {"subject": "ana"})())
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
        reads.append("titles")
        assert all(ns == "cited" for _, ns, _ in refs) and condition == "scoped"
        return {("memory", "cited", "known"): _head("loom.memory", "cited", "known", "Known fact")}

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
    assert reads == ["page", "cited", "titles"]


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
