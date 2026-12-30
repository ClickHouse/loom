"""Whether a live document replaces the document a write stores decides the marks the
write opens and answers (`anchoring`), the source part it raises
(`link_effects.plan_links`) and what its effects observe and close
(`link_effects.write_effects`). Only a replacing edge whose declaring document no label
hides from the writer counts, by the rule a list's `exclude_replaced` judges it by
(`document_links.replaced_targets_sql`): one the writer's label scope admits, or a plain
document of another namespace that carries no removal entry. A write whose only replacer
is hidden answers, opens and writes what it does with no replacer, after the same
statements and with the same `Server-Timing`; a replacer the writer reads still counts.
With no caller (the links leg, a worker's parse) only a plain document that carries no
removal counts, so the links leg never closes a mark a write opened because its replacer
was hidden from its writer.

The edges and the declaring documents are stored on clickhouse-local, and each statement
folds what ClickHouse read to answer it into the request's work, as the server's client
folds a statement's summary."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import link_effects, link_targets
from server.knowledge.app.link_effects import CloseReplaced, LinkWave, ObserveEdges
from server.knowledge.app.link_targets import LinkPlan
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import TargetHead, target_key
from server.knowledge.store import document_links
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, bytes_read, ddl, view
from tests.unit.test_anchoring import BILLING, GUIDE, T0, _doc, _plan, _World
from tests.unit.test_anchoring import world as world  # the registry, index and stores
from tests.unit.test_link_effects import (
    AT,
    OLD,
    PAGE,
    _code_mark,
    _edge,
    _item,
    _source,
    _Store,
    _Waves,
)
from tests.unit.test_link_effects import store as store  # the links and marks tables

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
OTHER = "other"
READ, HIDDEN = 7, 9  # a label set of a shadow the writer reads, and one it does not
REMOVAL = "fin#0:default_label"  # a removal entry of a target the writer does not hold
CALLER = AuthInfo(
    subject="user:ada", org=ORG, namespaces=("*",), roles=(), is_service_account=False
)
# The reads of the edges themselves, before the stand-ins of the worlds replace them.
_NAMING = document_links.naming
_REPLACED = link_targets.replaced


@pytest.fixture(autouse=True)
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The writer's scope over its targets, as the real loader builds it: each target's
    shadow, of which it reads READ alone, and a removal of the target it does not hold."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        return LabelScope(
            targets=names,
            shadows={naming.shadow_of(t): (READ,) for t in names},
            unheld={t: (REMOVAL,) for t in names},
            loaded={naming.shadow_of(t): frozenset({READ, HIDDEN}) for t in names},
        )

    monkeypatch.setattr(label_scope, "_loader", load)


# Each world's replacer of the written document, made from the document's namespace: the
# name it is stored under, its label set and its removal entries.
Replacer = tuple[str, int, tuple[str, ...]]
HIDDEN_REPLACERS: dict[str, Callable[[str], Replacer]] = {
    "labelled": lambda ns: (naming.shadow_of(ns), HIDDEN, ()),
    "removal_unheld": lambda ns: (ns, 0, (REMOVAL,)),
    "other_shadow": lambda ns: (naming.shadow_of(OTHER), READ, ()),
    "removal_elsewhere": lambda ns: (OTHER, 0, (REMOVAL,)),
}
READ_REPLACERS: dict[str, Callable[[str], Replacer]] = {
    "labelled_read": lambda ns: (naming.shadow_of(ns), READ, ()),
    "plain": lambda ns: (ns, 0, ()),
    "plain_elsewhere": lambda ns: (OTHER, 0, ()),
}


class _Counted(LocalCH):
    """A `LocalCH` that counts the statements it is sent, and notes the bytes ClickHouse
    read to answer each on the request's work, as the server's client notes a statement's
    summary."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.sent = 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent += 1
        read = bytes_read(self.setup, sql, params)
        request_work.note_ch_summary(
            {"read_rows": "0", "read_bytes": str(read), "elapsed_ns": "1000000"}
        )
        return await super().query_all(sql, params, **kw)


def _declarer(at: tuple[str, str], label: int, removed: tuple[str, ...]) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " content_sha256, label_set_id, reach_removed, ingested_at) VALUES"
        f" ('{ORG}', '{at[0]}', '{at[1]}', 'R', 'text', 1, 'h-r', {label}, {list(removed)},"
        " toDateTime('2026-05-17 12:00:00', 'UTC'))"
    )


def _replaces(edge_id: str, at: tuple[str, str], target: tuple[str, str]) -> str:
    return (
        "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
        " declared_by, target_namespace, target_uri, target_key, state, version) VALUES"
        f" ('{ORG}', '{at[0]}', '{at[1]}', 'replaces', '{edge_id}', 'frontmatter',"
        f" '{target[0]}', '{target[1]}', {target_key(ORG, *target)}, 'live', 1)"
    )


EDGE_ID = "00000000-0000-4000-8000-000000000001"


def _links(
    monkeypatch: pytest.MonkeyPatch, target: tuple[str, str], replacer: Replacer | None
) -> _Counted:
    """The links store's reads on clickhouse-local, holding `replacer`'s live replaces
    edge naming `target`, or no edge."""
    rows = []
    if replacer is not None:
        ns, label, removed = replacer
        rows = [_declarer((ns, "r.md"), label, removed), _replaces(EDGE_ID, (ns, "r.md"), target)]
    local = _Counted(
        "SET enable_quantized_codec = 1",
        *(ddl(t) for t in ("documents", "document_links", "document_link_targets")),
        view("document_link_targets_mv"),
        *rows,
    )
    monkeypatch.setattr(document_links, "naming", _NAMING)
    monkeypatch.setattr(link_targets, "replaced", _REPLACED)
    monkeypatch.setattr(document_links, "_default_client", lambda: local)
    return local


async def _as(local: _Counted, call: Callable[[], Awaitable[Any]]) -> Any:
    """`call` in an HTTP request made by `CALLER`, in a task of its own so the request's
    auth stays out of the test's context, with the statements it sent to `local`, the
    statements and bytes its work counts, and its `Server-Timing`."""

    async def bound() -> Any:
        set_current_auth(CALLER)
        with request_work.http_owner({}):
            bag = request_work.begin()
            out = await call()
            work = (local.sent, bag.ch_statements, bag.ch_read_bytes)
            return out, work, server_timing_header(5, narrowed=False)

    return await asyncio.create_task(bound())


# ---- the marks a write opens ----------------------------------------------------------


async def _anchored(
    world: _World, monkeypatch: pytest.MonkeyPatch, replacer: Callable[[str], Replacer] | None
) -> tuple[Any, ...]:
    """What a text change of the guide that still cites a definition the code lost plans
    and answers, with its statements, the work they count and its `Server-Timing`, in a
    world where `replacer` replaces the guide."""
    world.__init__()  # type: ignore[misc]
    ns = BILLING.code_namespace
    local = _links(monkeypatch, (ns, "doc://guide.md"), replacer(ns) if replacer else None)
    first = _doc(GUIDE)
    world.store(await _plan(first))
    world.defs = [d for d in world.defs if d.name != "charge"]
    edited = _doc(GUIDE.replace("Call `charge`", "Charge with `charge`"), version=2)
    plan, work, timing = await _as(
        local, lambda: _plan(edited, prior=first, at=T0 + timedelta(minutes=1))
    )
    opened = [t.after.cause for t in plan.marks.transitions if t.before is None]
    return plan.outcome, plan.marks.transitions, opened, work, timing


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_write_whose_only_replacer_is_hidden_opens_and_answers_as_with_none(
    world: _World, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when the write counts a replacing edge whose declaring document a label hides
    from its writer: it would open no mark where a write with no replacer opens one, so its
    answer, the marks it writes and the bytes its statements read would tell the writer
    that a document it cannot read replaces its own."""
    alone = await _anchored(world, monkeypatch, None)
    assert alone[2] == ["code"]
    assert await _anchored(world, monkeypatch, HIDDEN_REPLACERS[hidden]) == alone


@pytest.mark.parametrize("read", sorted(READ_REPLACERS))
async def test_a_replacer_the_writer_reads_still_keeps_every_mark_closed(
    world: _World, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when the write stops counting a replacer its writer reads: a document of its
    shadow under a label set it reads, a plain one of its namespace, or a plain one of
    another namespace that carries no removal."""
    outcome, _, opened, _, _ = await _anchored(world, monkeypatch, READ_REPLACERS[read])
    assert opened == [] and outcome.marks_open == []


# ---- the source part a write raises ---------------------------------------------------


async def _linked(
    store: _Store, monkeypatch: pytest.MonkeyPatch, replacer: Callable[[str], Replacer] | None
) -> tuple[Any, ...]:
    """What a write of the page that links an older revision of its source plans and
    answers, with its statements, the work they count and its `Server-Timing`, where
    `replacer` replaces the page."""
    store.edges, store.marks, store.reads = [], {}, []
    local = _links(monkeypatch, PAGE, replacer(PAGE[0]) if replacer else None)
    # one id for the page's new edge in every world, which its part is keyed by
    monkeypatch.setattr(
        link_effects, "_new_edge_id", lambda: "00000000-0000-4000-8000-0000000000e2"
    )
    head = TargetHead(4, "h4", "-", False)
    wave = LinkWave(ORG, AT)

    async def write() -> None:
        item = _item(LinkPlan((_source("kb/a.md", 3, head),)))
        await link_effects.plan_links(wave, [item], store.marks, links_open=False)

    _, work, timing = await _as(local, write)
    plan = wave.to_plan()
    links = [(r["edge_id"], r["state"], r["target_revision"]) for r in plan.links]
    return wave.outcomes[PAGE], plan.marks.transitions, links, work, timing


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_write_whose_only_replacer_is_hidden_raises_its_source_part(
    store: _Store, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when the link plan counts a replacing edge whose declaring document a label
    hides from the writer: the page would record its source with no part raised."""
    alone = await _linked(store, monkeypatch, None)
    assert alone[0].marks_open and alone[1]
    assert await _linked(store, monkeypatch, HIDDEN_REPLACERS[hidden]) == alone


@pytest.mark.parametrize("read", sorted(READ_REPLACERS))
async def test_a_replacer_the_writer_reads_still_holds_the_source_part_back(
    store: _Store, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    outcome, transitions, _, _, _ = await _linked(store, monkeypatch, READ_REPLACERS[read])
    assert outcome.marks_open == [] and transitions == []


# ---- what the effects observe and close -----------------------------------------------


# The page's edge to the written source, one version in every world: a new mark's id is
# made of the version of the edge its part was read from.
_PAGE_EDGE = _edge("e1", "kb/a.md")


async def _observed(
    store: _Store, monkeypatch: pytest.MonkeyPatch, replacer: Callable[[str], Replacer] | None
) -> tuple[Any, ...]:
    """What a write's effects write on a page built from the written source, with their
    statements, the work they count and the `Server-Timing`, where `replacer` replaces
    the page."""
    store.edges, store.marks = [_PAGE_EDGE], {}
    local = _links(monkeypatch, PAGE, replacer(PAGE[0]) if replacer else None)
    # one instant for the effects' wave in every world, which a new mark's id is made of
    monkeypatch.setattr(link_effects, "naive_utc_now_ms", lambda: AT)
    waves = _Waves()
    waves.install(monkeypatch)
    effects = {PAGE: [ObserveEdges(frozenset({"e1"}), {"e1": TargetHead(4, "h4", "-", False)})]}
    result, work, timing = await _as(
        local, lambda: link_effects.write_effects(ORG, effects, actor="human:ada")
    )
    (plan,) = waves.plans
    links = [(r["edge_id"], r["state"], r["target_revision_now"]) for r in plan.links]
    return links, plan.marks.transitions, result.written, work, timing


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_write_observes_a_page_whose_only_replacer_is_hidden_from_its_writer(
    store: _Store, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when the write's effects skip a page because of a replacer its writer cannot
    read: what they write, and so their statements, would tell that replacer apart from
    none."""
    alone = await _observed(store, monkeypatch, None)
    assert alone[0] == [("e1", "revised", 4)] and alone[2] == 1
    assert await _observed(store, monkeypatch, HIDDEN_REPLACERS[hidden]) == alone


async def test_a_write_skips_a_page_a_replacer_its_writer_reads_replaces(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    links, transitions, written, _, _ = await _observed(
        store, monkeypatch, READ_REPLACERS["labelled_read"]
    )
    assert (links, transitions, written) == ([], [], 0)


async def _closed_by_the_links_leg(
    store: _Store, monkeypatch: pytest.MonkeyPatch, replacer: Replacer
) -> int:
    """The marks the links leg closes on a document `replacer`'s live edge names."""
    store.edges, store.marks = [], {OLD: [_code_mark()]}
    _links(monkeypatch, OLD, replacer)
    waves = _Waves()
    waves.install(monkeypatch)
    close = marks.Close(
        how="replaced",
        by="human:bob",
        by_kind="person",
        channel="worker",
        at=AT,
        replaced_edge=EDGE_ID,
    )
    effects = {OLD: [CloseReplaced(EDGE_ID, close)]}
    result = await link_effects.write_effects(ORG, effects, actor=marks.WORKER_ACTOR)
    return result.closed


@pytest.mark.parametrize(
    "replacer",
    [*sorted(HIDDEN_REPLACERS), "labelled_read"],
)
async def test_the_links_leg_closes_no_mark_a_hidden_replacer_names(
    store: _Store, monkeypatch: pytest.MonkeyPatch, replacer: str
) -> None:
    """Fails when the links leg, which has no caller, closes the marks of a document whose
    replacer some label may hide from a reader of it: a write by that reader opened them
    as for a document no one replaces, and the leg would close them behind its answer.
    A labelled replacer counts for none, whoever may read it."""
    of = {**HIDDEN_REPLACERS, **READ_REPLACERS}[replacer]
    assert await _closed_by_the_links_leg(store, monkeypatch, of(OLD[0])) == 0


@pytest.mark.parametrize("plain", ["plain", "plain_elsewhere"])
async def test_the_links_leg_closes_the_marks_a_plain_replacer_names(
    store: _Store, monkeypatch: pytest.MonkeyPatch, plain: str
) -> None:
    assert await _closed_by_the_links_leg(store, monkeypatch, READ_REPLACERS[plain](OLD[0])) == 1
