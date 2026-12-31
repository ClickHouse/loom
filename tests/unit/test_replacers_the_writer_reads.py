"""Whether a live document replaces the document a write stores decides the marks the
write opens and answers (`anchoring`), the source part it raises
(`link_effects.plan_links`) and what its effects observe and close
(`link_effects.write_effects`). For a write's own planning and effects in a request a
replacing edge counts only when its declaring document is one the caller's label scope
over that document's own namespace admits (`link_targets.replacing`), each scope built
apart from the request (`namespace_labels.each_scope_apart`, `judged_apart`). A write
whose only replacer is hidden answers, opens and writes what it does with no replacer,
with the same work, `Server-Timing` and notes on the request, also when a scope's item
check reads a mirror; a replacer the writer reads still counts, in another namespace's
shadow too. A scope that could not be built hides its namespace's declarers and marks the
answer the server's. The legs that write for no one count every live replacer, whatever
its label: the links leg with no caller, and the follow leg inside a request too.

The edges and the declaring documents are stored on clickhouse-local, and each statement
folds what ClickHouse read to answer it into the request's work, as the server's client
folds a statement's summary. The label scopes are built by the request's loader
(`namespace_labels.request_scope`) over the label state each world gives."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import fail_closed, namespace_labels
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.app import document_effects, link_effects, link_targets
from server.knowledge.app.link_effects import CloseReplaced, LinkWave, ObserveEdges
from server.knowledge.app.link_targets import LinkPlan
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import TargetHead, target_key
from server.knowledge.store import document_links
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, bytes_read, ddl, view
from tests.unit.test_anchor_subject_replaced import DOC, _write
from tests.unit.test_anchor_subject_replaced import written as written  # the follow leg
from tests.unit.test_anchoring import BILLING, GUIDE, T0, _doc, _plan, _World
from tests.unit.test_anchoring import world as world  # the registry, index and stores
from tests.unit.test_link_effects import (
    AT,
    OLD,
    PAGE,
    _code_mark,
    _edge,
    _foreign,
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


@dataclass
class _LabelState:
    """What the request's loader reads in each world: the targets whose label state a read
    fails on (`failing`), those a platform grant admits the caller on (`platform`), those
    whose item check reads a mirror (`mirrored`), and the sets the caller reads in a shadow
    other than READ alone (`readable`)."""

    failing: set[str] = field(default_factory=set)
    platform: set[str] = field(default_factory=set)
    mirrored: set[str] = field(default_factory=set)
    readable: dict[str, tuple[int, ...]] = field(default_factory=dict)


@pytest.fixture(autouse=True)
def labels(monkeypatch: pytest.MonkeyPatch) -> _LabelState:
    """The request's loader over each target: of the target's shadow it reads READ alone
    unless the world says otherwise, and it does not hold the target's removal REMOVAL."""
    state = _LabelState()

    async def removals(org: str) -> None:
        return None

    async def scope_of(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        names = tuple(targets or ())
        for target in names:
            if target in state.failing:
                raise LabelStateUnavailable()
            if target in state.platform:
                request_work.note_platform_access(org, target)
        return LabelScope(targets=names, unheld={t: (REMOVAL,) for t in names})

    async def with_shadows(org: str, scope: LabelScope, **_: Any) -> LabelScope:
        if state.mirrored & set(scope.targets or ()):
            request_work.mark_mirrored()  # an item check that reads a sourced collection
        shadows = [naming.shadow_of(t) for t in scope.targets or ()]
        return replace(
            scope,
            shadows={s: state.readable.get(s, (READ,)) for s in shadows},
            loaded={s: frozenset({READ, HIDDEN}) for s in shadows},
        )

    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "_scope", scope_of)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    return state


# Each world's replacer of the written document, made from the document's namespace: the
# name it is stored under, its label set and its removal entries.
Replacer = tuple[str, int, tuple[str, ...]]
HIDDEN_REPLACERS: dict[str, Callable[[str], Replacer]] = {
    "labelled": lambda ns: (naming.shadow_of(ns), HIDDEN, ()),
    "removal_unheld": lambda ns: (ns, 0, (REMOVAL,)),
    "other_shadow_hidden": lambda ns: (naming.shadow_of(OTHER), HIDDEN, ()),
    "removal_elsewhere": lambda ns: (OTHER, 0, (REMOVAL,)),
}
READ_REPLACERS: dict[str, Callable[[str], Replacer]] = {
    "labelled_read": lambda ns: (naming.shadow_of(ns), READ, ()),
    "other_shadow_read": lambda ns: (naming.shadow_of(OTHER), READ, ()),
    "plain": lambda ns: (ns, 0, ()),
    "plain_elsewhere": lambda ns: (OTHER, 0, ()),
}
EVERY_REPLACER = {**HIDDEN_REPLACERS, **READ_REPLACERS}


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


def _declarers(rows: Sequence[tuple[tuple[str, str], int, tuple[str, ...]]]) -> str:
    """One insert of the declaring documents, at their address with their label set and
    removal entries: one part, read in key order."""
    values = ", ".join(
        f"('{ORG}', '{at[0]}', '{at[1]}', 'R', 'text', 1, 'h-r', {label}, {list(removed)},"
        " toDateTime('2026-05-17 12:00:00', 'UTC'))"
        for at, label, removed in rows
    )
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        f" content_sha256, label_set_id, reach_removed, ingested_at) VALUES {values}"
    )


def _replacing(rows: Sequence[tuple[str, tuple[str, str], tuple[str, str]]]) -> str:
    """One insert of the live replaces edges, by edge id, declaring address and target."""
    values = ", ".join(
        f"('{ORG}', '{at[0]}', '{at[1]}', 'replaces', '{edge_id}', 'frontmatter',"
        f" '{target[0]}', '{target[1]}', {target_key(ORG, *target)}, 'live', 1)"
        for edge_id, at, target in rows
    )
    return (
        "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
        f" declared_by, target_namespace, target_uri, target_key, state, version) VALUES {values}"
    )


def _edge_id(i: int) -> str:
    return f"00000000-0000-4000-8000-{i + 1:012d}"


EDGE_ID = _edge_id(0)


def _links(
    monkeypatch: pytest.MonkeyPatch,
    target: tuple[str, str],
    *replacers: Replacer,
    each: Sequence[tuple[str, str]] = (),
) -> _Counted:
    """The links store's reads on clickhouse-local, holding a live replaces edge naming
    `target`, or the i-th address of `each`, from each of `replacers`, the i-th at
    `r<i>.md` with the i-th edge id, in one insert read in key order."""
    at = [(ns, f"r{i}.md") for i, (ns, _, _) in enumerate(replacers)]
    named = list(each) or [target] * len(at)
    rows = []
    if replacers:
        rows = [
            _declarers([(a, r[1], r[2]) for a, r in zip(at, replacers, strict=True)]),
            _replacing([(_edge_id(i), a, named[i]) for i, a in enumerate(at)]),
        ]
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


async def _as(call: Callable[[], Awaitable[Any]]) -> SimpleNamespace:
    """`call` in an HTTP request made by `CALLER`, in a task of its own so the request's
    auth stays out of the test's context: its answer (`out`), and what it left on the
    request (`left`): the statements and bytes its work counts, past one statement of its
    own, its `Server-Timing`, the shadows noted as served, the platform grants kept for
    the call, whether the answer is the server's, and whether it read a mirror."""

    async def bound() -> SimpleNamespace:
        set_current_auth(CALLER)
        with request_work.http_owner({}):
            bag = request_work.begin()
            request_work.note_ch_summary(
                {"read_rows": "1", "read_bytes": "100", "elapsed_ns": "1000000"}
            )
            with request_work.collect_served() as served:
                out = await call()
            left = (
                (bag.ch_statements, bag.ch_read_bytes),
                server_timing_header(5, narrowed=False),
                served.admitted,
                request_work.take_platform_access(),
                fail_closed.answered_unverified(),
                bag.mirror_marked,
            )
            return SimpleNamespace(out=out, left=left)

    return await asyncio.create_task(bound())


# ---- the marks a write opens ----------------------------------------------------------


async def _anchored(
    world: _World, monkeypatch: pytest.MonkeyPatch, *replacers: Callable[[str], Replacer]
) -> tuple[Any, ...]:
    """What a text change of the guide that still cites a definition the code lost plans
    and answers, with what it left on the request, in a world where `replacers` replace
    the guide."""
    world.__init__()  # type: ignore[misc]
    ns = BILLING.code_namespace
    _links(monkeypatch, (ns, "doc://guide.md"), *(r(ns) for r in replacers))
    first = _doc(GUIDE)
    world.store(await _plan(first))
    world.defs = [d for d in world.defs if d.name != "charge"]
    edited = _doc(GUIDE.replace("Call `charge`", "Charge with `charge`"), version=2)
    done = await _as(lambda: _plan(edited, prior=first, at=T0 + timedelta(minutes=1)))
    plan = done.out
    opened = [t.after.cause for t in plan.marks.transitions if t.before is None]
    return plan.outcome, plan.marks.transitions, opened, done.left


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_write_whose_only_replacer_is_hidden_opens_and_answers_as_with_none(
    world: _World, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when the write counts a replacing edge whose declaring document a label hides
    from its writer: it would open no mark where a write with no replacer opens one, so its
    answer, the marks it writes, its work or its notes would tell the writer that a
    document it cannot read replaces its own."""
    alone = await _anchored(world, monkeypatch)
    assert alone[2] == ["code"]
    assert await _anchored(world, monkeypatch, HIDDEN_REPLACERS[hidden]) == alone


@pytest.mark.parametrize("read", sorted(READ_REPLACERS))
async def test_a_replacer_the_writer_reads_still_keeps_every_mark_closed(
    world: _World, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when the write stops counting a replacer its writer reads: a document of a
    shadow, its own namespace's or another's, under a label set it reads, or a plain one
    that carries no removal, of its namespace or another."""
    outcome, _, opened, _ = await _anchored(world, monkeypatch, READ_REPLACERS[read])
    assert opened == [] and outcome.marks_open == []


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_hidden_replacer_beside_a_readable_one_changes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    readable = READ_REPLACERS["other_shadow_read"]
    alone = await _anchored(world, monkeypatch, readable)
    assert alone[2] == []
    assert await _anchored(world, monkeypatch, HIDDEN_REPLACERS[hidden], readable) == alone


# ---- the source part a write raises ---------------------------------------------------


async def _linked(
    store: _Store, monkeypatch: pytest.MonkeyPatch, *replacers: Callable[[str], Replacer]
) -> tuple[Any, ...]:
    """What a write of the page that links an older revision of its source plans and
    answers, with what it left on the request, where `replacers` replace the page."""
    store.edges, store.marks, store.reads = [], {}, []
    _links(monkeypatch, PAGE, *(r(PAGE[0]) for r in replacers))
    # one id for the page's new edge in every world, which its part is keyed by
    monkeypatch.setattr(
        link_effects, "_new_edge_id", lambda: "00000000-0000-4000-8000-0000000000e2"
    )
    head = TargetHead(4, "h4", "-", False)
    wave = LinkWave(ORG, AT)

    async def write() -> None:
        item = _item(LinkPlan((_source("kb/a.md", 3, head),)))
        await link_effects.plan_links(
            wave, [item], store.marks, links_open=False, foreign=_foreign(store)
        )

    done = await _as(write)
    plan = wave.to_plan()
    links = [(r["edge_id"], r["state"], r["target_revision"]) for r in plan.links]
    return wave.outcomes[PAGE], plan.marks.transitions, links, done.left


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_write_whose_only_replacer_is_hidden_raises_its_source_part(
    store: _Store, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when the link plan counts a replacing edge whose declaring document a label
    hides from the writer: the page would record its source with no part raised."""
    alone = await _linked(store, monkeypatch)
    assert alone[0].marks_open and alone[1]
    assert await _linked(store, monkeypatch, HIDDEN_REPLACERS[hidden]) == alone


@pytest.mark.parametrize("read", sorted(READ_REPLACERS))
async def test_a_replacer_the_writer_reads_still_holds_the_source_part_back(
    store: _Store, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    outcome, transitions, _, _ = await _linked(store, monkeypatch, READ_REPLACERS[read])
    assert outcome.marks_open == [] and transitions == []


# ---- what the effects observe and close -----------------------------------------------


# The page's edge to the written source, one version in every world: a new mark's id is
# made of the version of the edge its part was read from.
_PAGE_EDGE = _edge("e1", "kb/a.md")


async def _observed(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    *replacers: Callable[[str], Replacer],
    from_write: bool = False,
) -> tuple[Any, ...]:
    """What a write's effects write on a page built from the written source, with what
    they left on the request, where `replacers` replace the page. With
    `from_write` the effects run as a stored write runs them
    (`document_effects._write_effects`), which answers no figure."""
    store.edges, store.marks = [_PAGE_EDGE], {}
    _links(monkeypatch, PAGE, *(r(PAGE[0]) for r in replacers))
    # one instant for the effects' wave in every world, which a new mark's id is made of
    monkeypatch.setattr(link_effects, "naive_utc_now_ms", lambda: AT)
    waves = _Waves()
    waves.install(monkeypatch)
    effects = {PAGE: [ObserveEdges(frozenset({"e1"}), {"e1": TargetHead(4, "h4", "-", False)})]}
    if from_write:

        async def source_changes(org: str, items: Any) -> dict[Any, Any]:
            return dict(effects)  # the written source's page, with its new head

        monkeypatch.setattr(link_effects, "source_changes", source_changes)
        done = await _as(lambda: document_effects._write_effects(ORG, [_item(None)], {}))
    else:
        done = await _as(
            lambda: link_effects.write_effects(ORG, effects, actor="human:ada", judged=True)
        )
    (plan,) = waves.plans
    links = [(r["edge_id"], r["state"], r["target_revision_now"]) for r in plan.links]
    written = None if from_write else done.out.written
    return links, plan.marks.transitions, written, done.left


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_write_observes_a_page_whose_only_replacer_is_hidden_from_its_writer(
    store: _Store, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when the write's effects skip a page because of a replacer its writer cannot
    read: what they write, their work or their notes would tell that replacer apart from
    none."""
    alone = await _observed(store, monkeypatch)
    assert alone[0] == [("e1", "revised", 4)] and alone[2] == 1
    assert await _observed(store, monkeypatch, HIDDEN_REPLACERS[hidden]) == alone


@pytest.mark.parametrize("read", sorted(READ_REPLACERS))
async def test_a_write_skips_a_page_a_replacer_its_writer_reads_replaces(
    store: _Store, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    links, transitions, written, _ = await _observed(store, monkeypatch, READ_REPLACERS[read])
    assert (links, transitions, written) == ([], [], 0)


async def test_a_hidden_edge_takes_no_place_of_the_limit(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the edges a request leaves out are dropped after the read's limit: a
    hidden edge read first would take the only place, and the replacer the writer reads
    would go uncounted."""
    monkeypatch.setattr(document_links, "NAMING_MAX", 1)
    hidden, readable = HIDDEN_REPLACERS["labelled"], READ_REPLACERS["labelled_read"]
    _links(monkeypatch, PAGE, hidden(PAGE[0]), readable(PAGE[0]))
    # With no caller both count, and the first read is the hidden one at r0.md.
    edges = await link_targets.replacing(ORG, [PAGE], judged=True)
    assert [e["edge_id"] for e in edges] == [EDGE_ID]
    done = await _as(lambda: link_targets.replacing(ORG, [PAGE], judged=True))
    assert [e["edge_id"] for e in done.out] == [_edge_id(1)]


async def _closed(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    replacer: Replacer,
    *,
    caller: bool,
) -> tuple[int, Any]:
    """The marks a `CloseReplaced` closes on a document `replacer`'s live edge names: the
    effects of the replacer's write by `CALLER`, or with no caller the links leg's; with
    what the write left on its request."""
    store.edges, store.marks = [], {OLD: [_code_mark()]}
    _links(monkeypatch, OLD, replacer)
    waves = _Waves()
    waves.install(monkeypatch)
    by = "human:ada" if caller else marks.WORKER_ACTOR
    close = marks.Close(
        how="replaced",
        by=by,
        by_kind="person",
        channel="cli" if caller else "worker",
        at=AT,
        replaced_edge=EDGE_ID,
    )
    effects = {OLD: [CloseReplaced(EDGE_ID, close)]}
    if not caller:
        result = await link_effects.write_effects(ORG, effects, actor=by, judged=False)
        return result.closed, None
    done = await _as(lambda: link_effects.write_effects(ORG, effects, actor=by, judged=True))
    return done.out.closed, done.left


@pytest.mark.parametrize("read", sorted(READ_REPLACERS))
async def test_a_write_closes_the_marks_of_the_document_its_readable_replacer_names(
    store: _Store, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when a replacer's own write leaves open the marks of the document it
    replaces although its writer reads it: a labelled one in its own namespace's shadow,
    or in another namespace's shadow, judged by the writer's scope over that one."""
    closed, _ = await _closed(store, monkeypatch, READ_REPLACERS[read](OLD[0]), caller=True)
    assert closed == 1


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_replacer_stored_under_a_set_its_writer_cannot_read_closes_in_the_links_leg(
    store: _Store, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """A writer who stores the replacer under a label set or a removal they cannot read
    closes nothing in their write, which answers as for a document no one replaces; the
    links leg, which has no caller, closes the marks."""
    of = HIDDEN_REPLACERS[hidden](OLD[0])
    assert (await _closed(store, monkeypatch, of, caller=True))[0] == 0
    assert (await _closed(store, monkeypatch, of, caller=False))[0] == 1


@pytest.mark.parametrize("replacer", sorted(EVERY_REPLACER))
async def test_the_links_leg_closes_the_marks_any_replacer_names(
    store: _Store, monkeypatch: pytest.MonkeyPatch, replacer: str
) -> None:
    """Fails when the links leg, which has no caller, leaves open the marks of a document
    a live document replaces, whatever that document's label."""
    of = EVERY_REPLACER[replacer](OLD[0])
    assert (await _closed(store, monkeypatch, of, caller=False))[0] == 1


async def test_effects_that_judge_a_replacer_in_another_namespace_note_nothing_on_the_request(
    store: _Store, monkeypatch: pytest.MonkeyPatch, labels: _LabelState
) -> None:
    """Fails when the scope a write's effects build over a replacer's namespace notes on
    the request: the shadow it admits among those served, or the platform grant that
    admitted its check for the call, which rows the writer may not read can bring in."""
    labels.platform.add(OTHER)
    # The loader notes both when a read of the request takes the scope.
    noted = await _as(lambda: label_scope.scope(ORG, [OTHER]))
    assert noted.left[2] == {naming.shadow_of(OTHER): {READ}}
    assert noted.left[3] == [(ORG, OTHER)]
    closed, left = await _closed(
        store, monkeypatch, READ_REPLACERS["other_shadow_read"](OLD[0]), caller=True
    )
    assert closed == 1
    assert left[2:] == ({}, [], False, False)


@pytest.mark.parametrize("read", ["other_shadow_read", "plain_elsewhere"])
async def test_a_scope_that_could_not_be_built_hides_its_namespace_and_marks_the_answer(
    store: _Store, monkeypatch: pytest.MonkeyPatch, labels: _LabelState, read: str
) -> None:
    """Fails when a replacer counts in a namespace whose label state went unread, or when
    the answer that left it out is not marked the server's."""
    labels.failing.add(OTHER)
    alone = await _observed(store, monkeypatch)
    failed = await _observed(store, monkeypatch, READ_REPLACERS[read])
    assert failed[:3] == alone[:3]
    assert failed[3][:4] == alone[3][:4] and failed[3][5] == alone[3][5]
    assert (alone[3][4], failed[3][4]) == (False, True)


async def test_the_or_across_namespaces_keeps_only_the_declarer_its_own_scope_admits(
    store: _Store, monkeypatch: pytest.MonkeyPatch, labels: _LabelState
) -> None:
    """Fails when the edge read ORs the scopes of the declaring namespaces so that one
    namespace's scope admits another's declarer: the writer reads set HIDDEN in OTHER's
    shadow and not in the page's, so a document of the page's shadow under HIDDEN would
    count beside one of OTHER's shadow under it if OTHER's scope admitted the set in any
    namespace's shadow."""
    labels.readable[naming.shadow_of(OTHER)] = (READ, HIDDEN)
    hidden = (naming.shadow_of(PAGE[0]), HIDDEN, ())
    readable = (naming.shadow_of(OTHER), HIDDEN, ())
    _links(monkeypatch, PAGE, hidden, readable)
    done = await _as(lambda: link_targets.replacing(ORG, [PAGE], judged=True))
    assert [(e["namespace"], e["edge_id"]) for e in done.out] == [
        (naming.shadow_of(OTHER), _edge_id(1))
    ]


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_scope_build_that_reads_a_mirror_leaves_the_request_unmarked(
    store: _Store, monkeypatch: pytest.MonkeyPatch, labels: _LabelState, hidden: str
) -> None:
    """Fails when the item check of a scope built for a hidden replacer's namespace marks
    the request as having read a mirror: its `Server-Timing` would lose the `ch` and `pg`
    parts a write with no replacer keeps, telling that replacer apart from none."""
    labels.mirrored |= {PAGE[0], OTHER}
    # A read of the request that takes such a scope marks it.
    noted = await _as(lambda: label_scope.scope(ORG, [OTHER]))
    assert noted.left[5] and "ch;" not in noted.left[1]
    alone = await _observed(store, monkeypatch)
    assert not alone[3][5] and "ch;" in alone[3][1]
    assert await _observed(store, monkeypatch, HIDDEN_REPLACERS[hidden]) == alone


@pytest.mark.parametrize("replacer", sorted(EVERY_REPLACER))
async def test_the_follow_leg_inside_a_request_counts_every_replacer_as_a_worker_does(
    written: dict[str, Any], monkeypatch: pytest.MonkeyPatch, replacer: str
) -> None:
    """Fails when the follow leg, run inside a request such as a repository refresh, judges
    the replacers by that request's caller: it would raise a part into a document a
    labelled document replaces where the worker's follow leg raises none, so the marks
    every reader shares would depend on who asked for the refresh, and its read would
    count in the request's work."""
    _links(monkeypatch, DOC, EVERY_REPLACER[replacer](DOC[0]))
    worker, _ = await _write(written)
    assert worker.marks.transitions == []
    written["plans"].clear()
    done = await _as(lambda: _write(written))
    plan, result = done.out
    assert (plan.marks.transitions, plan.anchors, result.raised) == (
        worker.marks.transitions,
        worker.anchors,
        0,
    )
    _links(monkeypatch, DOC)
    written["plans"].clear()
    alone = await _as(lambda: _write(written))
    assert alone.out[1].raised == 1
    assert done.left == alone.left


@pytest.mark.parametrize("hidden", sorted(HIDDEN_REPLACERS))
async def test_a_stored_write_observes_a_page_whose_only_replacer_is_hidden_from_its_writer(
    store: _Store, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when a stored write's effects (`document_effects._write_effects`) count every
    replacer rather than judging them for the writer: the write would skip observing a
    page whose only replacer its writer cannot read, so the marks and links it writes
    would tell that replacer apart from none."""
    alone = await _observed(store, monkeypatch, from_write=True)
    assert alone[0] == [("e1", "revised", 4)]
    assert await _observed(store, monkeypatch, HIDDEN_REPLACERS[hidden], from_write=True) == alone


async def test_a_declaring_namespace_past_the_cap_counts_as_hidden_in_name_order(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the declaring namespaces past the cap are not cut in name order. With
    room for one, the page's shadow sorts first and holds only a hidden replacer, of the
    second page, so a readable replacer in OTHER, of the first page, counts as hidden and
    the read answers as with no replacer. The reverse table's key order reads OTHER's edge
    first, as it names the page with the lower key, so a cut in that order keeps OTHER."""
    monkeypatch.setattr(document_links, "NAMING_MAX", 1)
    pages = sorted([PAGE, (PAGE[0], "kb/other.md")], key=lambda t: target_key(ORG, *t))
    _links(monkeypatch, PAGE)
    alone = await _as(lambda: link_targets.replacing(ORG, pages, judged=True))
    readable, hidden = (OTHER, 0, ()), (naming.shadow_of(PAGE[0]), HIDDEN, ())
    _links(monkeypatch, PAGE, readable, hidden, each=pages)
    done = await _as(lambda: link_targets.replacing(ORG, pages, judged=True))
    assert done.out == [] and done.left == alone.left
