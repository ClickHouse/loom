"""`server.memory.app.type_filter`: a type filter resolves in the namespace's type tree to
the type and its subtypes, or refuses naming the accepted types; a request's labels are
read once each within its budget, which runs out on its bounds or a vote's row cap and
refuses on any other failure; a type set and the type counts read once."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, ValidationError
from server.identity.domain import type_tree
from server.identity.domain.type_tree import TypeEntry
from server.memory.app import type_filter
from server.memory.app.type_filter import LabelBudget, resolve, too_broad

TREE = type_tree.build(
    [
        TypeEntry("component", "accepted"),
        TypeEntry("service", "accepted", ("svc",), parent="component"),
        TypeEntry("microservice", "accepted", parent="service"),
        TypeEntry("vendor", "pending"),
        TypeEntry("old", "retired"),
    ]
)
CAPPED = RuntimeError("Code: 158. DB::Exception: Limit for rows to read exceeded")


def test_a_type_admits_itself_and_its_subtypes_by_its_name_or_an_alias() -> None:
    got = resolve(TREE, "n", "svc")
    assert (got.asked, got.names, got.subtype_hint) == (
        "service",
        frozenset({"service", "microservice"}),
        "microservice",
    )
    assert resolve(TREE, "n", "Component").names == {"component", "service", "microservice"}
    assert not got.admits(None) and not got.admits("component") and got.admits("microservice")


@pytest.mark.parametrize("spelling", ["nope", "old"])
def test_an_unknown_or_retired_type_is_refused_listing_the_accepted_ones(spelling: str) -> None:
    with pytest.raises(ValidationError) as refused:
        resolve(TREE, "n", spelling)
    assert refused.value.extra == {"reason": "entity_type_unknown", "entity_type": spelling}
    assert str(refused.value) == (
        f"No entity type {spelling} in 'n'. Accepted types: component, microservice, service; "
        'namespace.list_ontology {kind: "entity_type"} lists them all.'
    )


def test_a_pending_type_is_refused_until_an_admin_accepts_it() -> None:
    with pytest.raises(ValidationError) as refused:
        resolve(TREE, "n", "vendor")
    assert refused.value.extra["reason"] == "entity_type_pending"
    assert str(refused.value).startswith(
        "vendor is pending in 'n'; an admin accepts it before it can filter. Accepted types:"
    )


def test_a_namespace_with_no_accepted_type_says_how_to_add_one() -> None:
    with pytest.raises(ValidationError) as refused:
        resolve(type_tree.EMPTY, "n", "service")
    assert str(refused.value) == (
        "'n' has no accepted entity types; an admin adds them with namespace.register_ontology."
    )


def test_a_type_too_broad_names_a_subtype_when_it_has_one() -> None:
    assert str(too_broad(resolve(TREE, "n", "service"), "n")) == (
        "service covers more than 10,000 entities in 'n'; add subject, object or entity, "
        "or name a subtype (microservice)"
    )
    leaf = too_broad(resolve(TREE, "n", "microservice"), "n")
    assert str(leaf).endswith("add subject, object or entity")
    assert leaf.extra == {"reason": "entity_type_too_broad", "entity_type": "microservice"}


class VoteCH:
    """Answers each vote with `labels` of the names it reads, or raises `fail`; records
    the names each vote read."""

    def __init__(self, labels: dict[str, str], fail: Exception | None = None) -> None:
        self.labels = labels
        self.fail = fail
        self.votes: list[list[str]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        if "WITH voting" not in sql:
            return []
        self.votes.append(list(params["entities"]))
        if self.fail is not None:
            raise self.fail
        return [
            {"entity": n, "entity_type": self.labels[n], "rows": 1}
            for n in params["entities"]
            if n in self.labels
        ]


@pytest.fixture
def noted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        type_filter.degradations, "partial", lambda op, effect, *_a: seen.append((op, effect))
    )
    return seen


def _budget(ch: VoteCH) -> LabelBudget:
    return LabelBudget(ch, org="o", namespace="n", accepted=["service"], op="facts.list")


@pytest.mark.asyncio
async def test_each_name_is_labelled_once_by_its_clusters_votes(noted: list[Any]) -> None:
    ch = VoteCH({"billing api": "service"})
    budget = _budget(ch)
    got = await budget.labels({"billing": ("billing", "billing api"), "x": ("x",)})
    assert dict(got) == {"billing": "service"}
    await budget.labels({"billing": ("billing", "billing api"), "x": ("x",)})
    assert ch.votes == [["billing", "billing api", "x"]]
    assert not budget.exhausted and noted == []


@pytest.mark.asyncio
async def test_a_budget_holds_the_labels_it_read_and_names_the_ones_it_did_not(
    monkeypatch: pytest.MonkeyPatch, noted: list[Any]
) -> None:
    # `x` was read and has no type, `c` was not read. Fails when a name read with no type
    # counts as unread, so its type is read twice.
    monkeypatch.setattr(type_filter, "LABEL_NAMES_MAX", 2)
    budget = _budget(VoteCH({"a": "service"}))
    await budget.labels({n: (n,) for n in ("a", "x", "c")})
    assert budget.held(["a", "x", "c"]) == ({"a": "service"}, ["c"])


@pytest.mark.asyncio
async def test_a_budget_reads_its_chunks_and_runs_out_past_its_names(
    monkeypatch: pytest.MonkeyPatch, noted: list[Any]
) -> None:
    monkeypatch.setattr(type_filter, "LABEL_CHUNK", 2)
    monkeypatch.setattr(type_filter, "LABEL_NAMES_MAX", 5)
    ch = VoteCH({})
    budget = _budget(ch)
    await budget.labels({n: (n,) for n in "abcdefg"})
    assert ch.votes == [["a", "b"], ["c", "d"], ["e"]]
    assert budget.exhausted and noted == [("facts.list", "entity_types_capped")]


@pytest.mark.asyncio
async def test_a_name_the_clusters_of_one_read_share_is_counted_once(
    monkeypatch: pytest.MonkeyPatch, noted: list[Any]
) -> None:
    # Each name of one cluster labelled on its own binds the cluster's three names once.
    # Fails when the budget counts each entity's cluster apart (nine names here).
    monkeypatch.setattr(type_filter, "LABEL_NAMES_MAX", 3)
    ch = VoteCH({"a": "service"})
    budget = _budget(ch)
    got = await budget.labels({"a": ("a", "b", "c"), "b": ("b", "a", "c"), "c": ("c", "a", "b")})
    assert dict(got) == {"a": "service", "b": "service", "c": "service"}
    assert ch.votes == [["a", "b", "c"]]
    assert not budget.exhausted and noted == []


@pytest.mark.asyncio
async def test_a_budget_runs_out_after_its_reads(
    monkeypatch: pytest.MonkeyPatch, noted: list[Any]
) -> None:
    monkeypatch.setattr(type_filter, "LABEL_CHUNK", 1)
    ch = VoteCH({})
    budget = _budget(ch)
    await budget.labels({n: (n,) for n in "abcde"})
    assert len(ch.votes) == type_filter.LABEL_READS_MAX and budget.exhausted


@pytest.mark.asyncio
async def test_a_vote_past_its_row_cap_runs_the_budget_out(noted: list[Any]) -> None:
    budget = _budget(VoteCH({}, fail=CAPPED))
    assert dict(await budget.labels({"a": ("a",)})) == {}
    assert budget.exhausted and noted == [("facts.list", "entity_types_capped")]


@pytest.mark.asyncio
async def test_any_other_failed_vote_refuses() -> None:
    with pytest.raises(BackendUnavailableError) as refused:
        await _budget(VoteCH({}, fail=RuntimeError("TIMEOUT"))).labels({"a": ("a",)})
    assert refused.value.extra["reason"] == "entity_types_unread"
    assert refused.value.extra["retry_after_s"] == 10


class SetCH:
    def __init__(self, rows: list[dict[str, Any]] | Exception) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


@pytest.mark.asyncio
async def test_a_type_set_is_none_past_its_bound() -> None:
    f = resolve(TREE, "n", "service")
    rows = [{"namespace": "n", "entities": ["checkout"]}]
    assert await type_filter.entity_set(SetCH(rows), "o", "n", f) == {"checkout"}
    many = [{"namespace": "n", "entities": [f"e{i}" for i in range(type_filter.TYPE_SET_MAX + 1)]}]
    assert await type_filter.entity_set(SetCH(many), "o", "n", f) is None
    # A namespace with none of the type's entities has no row.
    assert await type_filter.entity_set(SetCH([]), "o", "n", f) == frozenset()
    with pytest.raises(BackendUnavailableError):
        await type_filter.entity_set(SetCH(RuntimeError("TIMEOUT")), "o", "n", f)


@pytest.mark.asyncio
async def test_a_type_set_past_its_row_cap_is_refused_for_that_cause() -> None:
    # Fails when the refusal says the type is too broad, which a narrow type in a
    # namespace of many type rows is not, or names a subtype, which reads the same rows.
    with pytest.raises(ValidationError) as refused:
        await type_filter.entity_set(SetCH(CAPPED), "o", "n", resolve(TREE, "n", "service"))
    assert str(refused.value) == (
        "Could not read the entities of service in 'n' within the read's row cap; "
        "add subject, object or entity"
    )
    assert refused.value.extra == {"reason": "entity_type_too_broad", "entity_type": "service"}


@pytest.mark.asyncio
async def test_the_counts_give_every_accepted_type_and_none_when_they_fail(
    monkeypatch: pytest.MonkeyPatch, noted: list[Any]
) -> None:
    monkeypatch.setattr(type_filter, "get_client", lambda: SetCH([{"entity_type": "a", "n": 3}]))
    assert await type_filter.type_counts("o", "n", ["b", "a"]) == {"a": 3, "b": 0}
    assert await type_filter.type_counts("o", "n", []) == {}
    monkeypatch.setattr(type_filter, "get_client", lambda: SetCH(RuntimeError("TIMEOUT")))
    assert await type_filter.type_counts("o", "n", ["a"]) is None
    assert noted == [("namespace.list_ontology", "type_counts_unread")]
