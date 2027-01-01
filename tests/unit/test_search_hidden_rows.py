"""Two reads of `memory.search` that take every namespace of the search judge each row by
the request's label scope, so a row the caller is not served answers as no row.

Under an audience, the search asks whether the namespaces it reads, or ones the audience
cut, hold a row of one user, which no count covers (`embeddings.holds_user_rows`, sent by
`audience_count._reads`). One that does marks the tally, and the memory leg's coverage
then reads partial for the audience. The rows it judges are those the request's caller
reads: the rows the request's scope reads, and those of the label sets its audience
withheld (`label_scope.withheld_scope`).

Before its legs, the search asks which spellings of its names a searchable row holds
(`entities.held_entity_spellings`). A held spelling joins the names its legs bind, and the
search's `identity` entry lists it.

A defect these fail on: a row of one user that carries a removal the caller does not hold,
or that lies in a label set of the shadow the caller does not read, marking the tally; a
row of one user the caller reads in the shadow, under a set the audience reads or one it
withheld, leaving it unmarked; and a spelling only a hidden row holds held, bound and
listed.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.auth.fanout import AudienceCut
from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import identity as identity_app
from server.memory.app import retrieval
from server.memory.app.search import audience_count, output
from server.memory.domain.search_types import SearchHit, SearchQuery
from server.memory.store import entities
from tests.unit.ch_fake import identity_has_time
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, LocalCH
from tests.unit.test_identity import _ch
from tests.unit.test_memory_audience_count import HITS, _counted, _ctx
from tests.unit.test_search_identity import _scope

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

# The audience count's namespace (`test_memory_audience_count._ctx`) and its shadow.
ORG, NS = "acme", "k"
SHADOW = shadow_of(NS)

# A stored row of the embeddings: its namespace, user, label set, removal entries and
# entities.
Row = tuple[str, str, int, tuple[str, ...], tuple[str, ...]]

# The scopes a reader of a namespace may hold: one that leaves out the namespace's rows
# that carry the removal `other`, which the reader does not hold; one that reads its
# shadow's label set 1; and, under an audience, one that reads set 1, which the caller and
# the audience both read, and withholds set 3, which the caller reads and the audience
# does not. None reads set 2.
KINDS = ("leaves removed rows out", "reads a set", "withholds a set")


def _labels(kind: str, targets: tuple[str, ...]) -> LabelScope:
    """The scope of `kind` over `targets`."""
    sets = {shadow_of(t): (1,) for t in targets}
    if kind == "leaves removed rows out":
        return LabelScope(targets=targets, unheld={t: ("other",) for t in targets})
    if kind == "reads a set":
        return LabelScope(targets=targets, shadows=sets)
    return LabelScope(targets=targets, shadows=sets, withhold={s: (3,) for s in sets})


def _hidden(scope: str, ns: str, user: str, ents: tuple[str, ...] = ()) -> Row:
    """A row of `ns` that `scope` leaves out: one of set 2 in the shadow, or one of the
    namespace that carries the removal `other`."""
    if scope == "leaves removed rows out":
        return (ns, user, 0, ("other",), ents)
    return (shadow_of(ns), user, 2, (), ents)


def _world(org: str, rows: list[Row]) -> LocalCH:
    """A ClickHouse over the embeddings `rows` of `org`, each live and active."""
    inserts = [
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, memory_key, "
        "label_set_id, reach_removed, entities, embedding, memory_key_embedding) "
        f"SELECT '{org}', '{ns}', 'a', '{user}', 'k{i}', {label}, {list(removed)}, "
        f"{list(ents)}, arrayWithConstant(3072, 0.5), arrayWithConstant(3072, 0.5)"
        for i, (ns, user, label, removed, ents) in enumerate(rows)
    ]
    return LocalCH(*EMBEDDINGS, *inserts)


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Install a loader whose scope of the targets asked is of the kind given, under the
    ClickHouse memory authority."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    def install(kind: str) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return _labels(kind, targets or ())

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def audience(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request under an audience, whose main legs find `HITS` and whose reads of the rows
    the audience withheld for their label find none."""
    monkeypatch.setattr(audience_count.reach, "narrowed", lambda: True)

    async def vector_search(q: SearchQuery) -> list[SearchHit]:
        return [] if q.label is not None else list(HITS[q.namespace])

    monkeypatch.setattr(retrieval, "vector_search", vector_search)


async def _marked(rows: list[Row], monkeypatch: pytest.MonkeyPatch) -> bool:
    """Whether a search under the audience, over a store of `rows`, cutting no namespace,
    marks its tally: what the memory leg's coverage reads as partial for the audience."""
    clear_all()
    monkeypatch.setattr(ch_mod, "_ch", _world(ORG, rows))
    tally = await _counted(_ctx(top_k=2), AudienceCut())
    return tally.audience_uncounted


# The rows every reader of NS reads: rows of no user, of the namespace and of set 1.
SERVED: list[Row] = [(NS, "-", 0, (), ()), (SHADOW, "-", 1, (), ())]


@pytest.mark.parametrize("scope", KINDS)
async def test_a_hidden_row_of_one_user_does_not_mark_the_tally(
    scope: str,
    scope_of: Callable[[str], None],
    audience: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope_of(scope)
    alone = await _marked(SERVED, monkeypatch)
    beside = await _marked([*SERVED, _hidden(scope, NS, "u1")], monkeypatch)
    assert alone is beside is False


@pytest.mark.parametrize(
    ("scope", "row"),
    [
        ("leaves removed rows out", (NS, "u1", 0, (), ())),
        ("reads a set", (SHADOW, "u1", 1, (), ())),
        ("withholds a set", (SHADOW, "u1", 1, (), ())),
        ("withholds a set", (SHADOW, "u1", 3, (), ())),
    ],
    ids=["of the namespace", "of a set it reads", "of a set both read", "of a withheld set"],
)
async def test_a_row_of_one_user_the_caller_reads_marks_the_tally(
    scope: str,
    row: Row,
    scope_of: Callable[[str], None],
    audience: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audience serves the rows of no user, in the namespace and its shadow alike:
    one the caller reads, under a set the audience reads or one it withheld, is cut."""
    scope_of(scope)
    assert await _marked([*SERVED, row], monkeypatch) is True


# The spelling read: asked `Tomas`, whose map joins `tommy` to it, the spelling `toma` has
# no map row; a searchable row that names it makes the legs bind it.
SPELLED_NS = "n"
SPELLED_SHADOW = shadow_of(SPELLED_NS)
SPELLED: list[Row] = [(SPELLED_NS, "-", 0, (), ("tomas",))]


async def _held(rows: list[Row]) -> set[str]:
    return await entities.held_entity_spellings(
        _world("o", rows), org="o", namespaces=[SPELLED_NS], spellings=["toma", "tomas"]
    )


@pytest.mark.parametrize("scope", KINDS)
async def test_a_spelling_only_a_hidden_row_holds_is_not_held(
    scope: str, scope_of: Callable[[str], None]
) -> None:
    scope_of(scope)
    alone = await _held(SPELLED)
    beside = await _held([*SPELLED, _hidden(scope, SPELLED_NS, "-", ("toma",))])
    assert alone == beside == {"tomas"}


@pytest.mark.parametrize("label", [1, 3], ids=["a set it reads", "a withheld set"])
async def test_a_spelling_counts_for_a_set_the_request_reads_and_not_one_withheld(
    label: int, scope_of: Callable[[str], None]
) -> None:
    """A row of a set the request reads is one its legs serve; one of a set its audience
    withheld is not, so a spelling only that row holds is not held."""
    scope_of("withholds a set")
    held = await _held([*SPELLED, (SPELLED_SHADOW, "-", label, (), ("toma",))])
    assert held == ({"toma", "tomas"} if label == 1 else {"tomas"})


async def test_the_identity_entry_lists_no_spelling_only_a_hidden_row_holds(
    scope_of: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The search's `identity` entry for `Tomas` lists the names its legs bound: `toma`,
    which only a row of a set the request does not read names, is not one of them."""
    identity_has_time(monkeypatch)
    scope_of("reads a set")
    monkeypatch.setattr(output, "request_scope", lambda: WHOLE_NAMESPACE)
    real = entities.held_entity_spellings

    async def entry(rows: list[Row]) -> tuple[list[str], int]:
        async def held(_ch: Any, **kw: Any) -> set[str]:
            return await real(_world("o", rows), **kw)

        monkeypatch.setattr(identity_app, "held_entity_spellings", held)
        request = MemorySearchInput(org="o", namespace="n", query="q", entity_filter=["Tomas"])
        run = await _scope(monkeypatch, _ch({"tommy": "tomas"}), request, [])
        ctx = SimpleNamespace(
            input=request,
            effective_entity_filter=run.effective_entity_filter,
            entity_filter_by_ns=run.entity_filter_by_ns,
            identity_by_ns=run.identity_by_ns,
        )
        [tomas] = output._identity_block(ctx, [])  # type: ignore[arg-type]
        return sorted(tomas.members_used), tomas.members_total

    alone = await entry(SPELLED)
    beside = await entry([*SPELLED, (SPELLED_SHADOW, "-", 2, (), ("toma",))])
    assert alone == beside == (["tomas", "tommy"], 2)
