"""`governance.labelled_list`: each view's role and refusal, the namespaces view that names
no namespace the caller does not read and reads no audit row, titles only for rows the
caller reads whole, cited items cut to the caller's reads, and a stable cursor."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts, ReviewNames
from server.core import label_scope
from server.core.errors import AuthInsufficientError
from server.core.label_scope import LabelScope
from server.memory.api.models_declassify import GovernanceLabelledListInput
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

    monkeypatch.setattr(declassify, "refuse_bots", lambda: None)
    monkeypatch.setattr(declassify.sharing, "groups_of", groups_of)
    monkeypatch.setattr(declassify, "current_auth", lambda: type("A", (), {"subject": "ana"})())
    monkeypatch.setattr(store.ch, "get_client", no_client)
    return state


def _list(view: str, namespace: str = "legal", **fields: Any) -> GovernanceLabelledListInput:
    return GovernanceLabelledListInput(org="acme", namespace=namespace, view=view, **fields)


@pytest.mark.parametrize(
    ("view", "text"),
    [
        ("rows", "Labelled outputs of legal need its declassify role."),
        ("removal_lapsed", "Labelled outputs of legal need its declassify role."),
        ("target_counts", "Labelled outputs of legal need admin or the declassify role on legal."),
        (
            "declared_complete",
            "Labelled outputs of legal need admin or the declassify role on legal.",
        ),
        (
            "external_content",
            "Labelled outputs of legal need admin or the declassify role on legal.",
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

    async def sets_naming(org: str, entries: Any) -> dict[str, dict[int, tuple[str, ...]]]:
        return {"team~derived": {1: ("legal#0",), 2: ("hr#0", "legal#0")}}

    async def page(org: str, r: store.Rows, **kw: Any) -> list[store.Selected]:
        reads.append("page")
        return rows

    async def cited(org: str, targets: Any, **kw: Any) -> dict[tuple[str, str], tuple[str, ...]]:
        reads.append("cited")
        return {
            ("m1", ""): (
                "memory:cited/known",
                "memory:secret/hidden",
                "knowledge:cited/kb://gone",
            )
        }

    async def cited_titles(org: str, refs: Any, condition: str, params: Any) -> dict[Any, Any]:
        reads.append("titles")
        assert all(ns == "cited" for _, ns, _ in refs)
        return {("memory", "cited", "known"): ("cited", "Known fact", 3)}

    async def where(params: Any, **kw: Any) -> str:
        return "1"

    monkeypatch.setattr(store, "sets_naming", sets_naming)
    monkeypatch.setattr(store, "page", page)
    monkeypatch.setattr(store, "cited", cited)
    monkeypatch.setattr(store, "cited_titles", cited_titles)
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


def test_the_cursor_reads_back() -> None:
    at = datetime(2026, 1, 2, 3, 4, 5)
    cursor = labelled_list._encode([at, "loom.memory", "m1"])
    assert labelled_list._decode(cursor) == (at, "loom.memory", "m1")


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
