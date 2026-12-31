"""What an audit page's label filter leaves on the request when the label scopes it takes
are built for real (`namespace_labels.request_scope`, `_with_shadows`, `item_check.check`),
and the per-item decisions its rows name are checked for real
(`decision_mirror.admitted_item_hmacs`), over rows the page reads past and leaves out.

The scope of a hidden row's target asks the gate about every namespace its shadow's sets
name and checks the items of the sets the caller's entries admit: the item check marks the
request as one that read a mirror, notes `degraded` when it cannot read the sources, and a
platform grant that admits a check would leave a `namespace.platform_access` row. These
tests fail when any of that differs between a page with and without a hidden row, or when
the answer does not note the scope of a row it serves. Only storage is stubbed: the
shadow's label sets and item sets, the namespaces' facts, the mirrors' owners, the
decisions' records, the read plan's sources and the caller's grants.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, fail_closed, namespace_labels
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets, _OrgState
from server.core import audit_label, ch, label_scope, per_item_scope, pg, request_work
from server.core.label_scope import ItemRef, LabelScope
from server.core.per_item_scope import RECALL_LIMIT, Items, PerItemScope, Rows
from server.insights.app import audit_pages
from server.insights.store.audit import AuditRow
from server.knowledge.app import item_check, removal_audit, source_access, source_documents
from server.knowledge.store import mirrors as mirrors_repo
from server.memory.app import decision_mirror
from server.observability import degradations
from server.operations.base import Role
from server.transport.http import server_timing_header

# Each page takes its targets' scopes in name order: F's before H's, those before N's, P's
# and S's.
ORG, N, P = "acme", "team", "web"
F, H, S, W = "finance", "hr", "sales", "wiki"
LEGAL, VAULT, COL, COL2 = "legal", "vault", "col", "col2"
M1, M2 = "acl-" + "a" * 24, "acl-" + "b" * 24
X, Y = ItemRef(M1, "https://docs.example.com/x"), ItemRef(M2, "https://docs.example.com/y")
BOUND = label_scope.LABEL_ITEM_ROWS_LOADED_MAX
# In N's shadow: 31 carries X and names legal, which the caller reaches; 32 names legal and
# vault, which it does not reach, so a row labelled with it is left out; 33 carries Y, whose
# collection a recall limit refuses. In P's shadow: 41 names legal alone. In H's: 51 names
# legal and carries the whole bound of item rows, and 52 names legal and vault; in F's, 81
# and 82 as those. In S's: 61 names legal and carries X. In W's: 71, as 31, carries X.
SETS = {
    f"{N}~derived": (
        ShadowSet(31, (f"{LEGAL}#0",), 101, 1),
        ShadowSet(32, (f"{LEGAL}#0", f"{VAULT}#0")),
        ShadowSet(33, (f"{LEGAL}#0",), 103, 1),
    ),
    f"{P}~derived": (ShadowSet(41, (f"{LEGAL}#0",)),),
    f"{H}~derived": (
        ShadowSet(51, (f"{LEGAL}#0",), 105, BOUND),
        ShadowSet(52, (f"{LEGAL}#0", f"{VAULT}#0")),
    ),
    f"{F}~derived": (
        ShadowSet(81, (f"{LEGAL}#0",), 108, BOUND),
        ShadowSet(82, (f"{LEGAL}#0", f"{VAULT}#0")),
    ),
    f"{S}~derived": (ShadowSet(61, (f"{LEGAL}#0",), 106, 1),),
    f"{W}~derived": (ShadowSet(71, (f"{LEGAL}#0",), 101, 1),),
}
ITEMS = {101: (X,), 103: (Y,), 105: (X,), 106: (X,), 108: (Y,)}
OWNERS = {M1: COL, M2: COL2}
# The item each per-item decision of a mirror governs from, whatever its key.
GOVERNS = {M1: X, M2: Y}
T0 = datetime(2030, 1, 1, tzinfo=UTC)
READ = PerItemScope(Items.ADMITTED, Rows.ADMITTED)


def _label(target: str, label_set: int) -> dict[str, Any]:
    return {
        "namespace": f"{target}~derived",
        "input_namespaces": [],
        "label_set_id": label_set,
        "reach_removed": [],
    }


def _row(n: int, *labels: dict[str, Any]) -> AuditRow:
    subject: dict[str, Any] = {"memory_key": f"k{n}"}
    if labels:
        subject["row_labels"] = list(labels)
    return AuditRow(
        ts=T0 + timedelta(seconds=n),
        event_type="memory.sensitive_read",
        org=ORG,
        namespace=N,
        actor="sa:reader",
        subject=json.dumps(subject, sort_keys=True),
        request_id=f"r{n:04d}",
    )


def _decision(n: int, collection: str) -> AuditRow:
    """The audit row of a read of the per-item decision at key `k{n}` of `collection`'s
    mirror, read through the item it governs from (`audit_label.item_entry`)."""
    mirror = {c: m for m, c in OWNERS.items()}[collection]
    digest = decision_mirror.item_hmac(mirror, GOVERNS[mirror].source_uri)
    return _row(n, audit_label.item_entry(collection, mirror, digest))


class _Plan:
    """A read plan whose sources admit every item asked but those of `unlisted`, whose
    lists leave the caller out (`source_access.ReadPlan`)."""

    failed = False
    sources = {("s1", M1): COL, ("s2", M2): COL2}

    def __init__(self, unread: bool, unlisted: frozenset[ItemRef]) -> None:
        self.unread = unread
        self.unlisted = unlisted

    async def check(self, docs: Sequence[dict[str, Any]], *, chunks: bool) -> list[Any]:
        return [
            SimpleNamespace(document=d)
            for d in docs
            if ItemRef(d["namespace"], d["source_uri"]) not in self.unlisted
        ]

    check_left_out = check

    def past_age(self, found: Any) -> bool:
        return False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A caller whose grants `w.reaches` lists, those a platform grant admits in
    `w.platform`; every other namespace refuses it. `w.unread` fails the plan's read of the
    sources, as `source_access.prepare` does when the evidence cannot be read, and
    `w.unreadable` fails it for those collections alone; the lists of the items in
    `w.unlisted` leave the caller out. The read of the per-item decisions' records fails for
    the mirrors in `w.records_unread`; `w.record_reads` counts them."""
    auth = AuthInfo(
        subject="ops", org=ORG, namespaces=(N,), roles=(Role.VIEWER,), is_service_account=False
    )
    w = SimpleNamespace(
        auth=auth,
        reaches={N, P, LEGAL, COL, COL2},
        platform=frozenset[str](),
        unread=False,
        unreadable=frozenset[str](),
        unlisted=frozenset[ItemRef](),
        refused=frozenset[str](),
        records_unread=frozenset[str](),
        shadow_reads=0,
        record_reads=0,
    )

    async def claims(
        _auth: Any, _role: Any, org: Any = None, namespace: Any = None, **_: Any
    ) -> bool:
        if namespace not in w.reaches:
            raise PermissionError(f"no grant on {namespace}")
        return namespace in w.platform

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        w.shadow_reads += 1
        return {s: ShadowSets(SETS.get(s, ())) for s in shadows}

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        return [(i, item.mirror, item.source_uri) for i in ids for item in ITEMS.get(i, ())]

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def requested(org: str) -> namespace_labels.Requested:
        return namespace_labels.NONE_REQUESTED

    async def removals(org: str) -> Any:
        return namespace_labels._Removals(None)

    async def scope_of(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets)

    async def owners_of(pairs: Any, *, live_only: bool) -> dict[tuple[str, str], str]:
        return {(org, m): OWNERS[m] for org, m in pairs if m in OWNERS}

    async def prepare(org: str, namespaces: list[str], **_: Any) -> _Plan:
        """`source_access.prepare` over sources that exist: the viewer check of each
        namespace, then the mark of a read of a mirror, or on a failed read `degraded` and
        the mark."""
        for namespace in sorted(set(namespaces)):
            await authz.check_authorized(auth, Role.VIEWER, org, namespace)
        if w.unread or not w.unreadable.isdisjoint(namespaces):
            degradations.partial("knowledge", "mirror_unread")
            request_work.mark_mirrored()
            return _Plan(True, w.unlisted)
        scope = per_item_scope.current()
        if scope.items is Items.ADMITTED and not scope.checks_rows:
            request_work.mark_mirrored()
        return _Plan(False, w.unlisted)

    async def refused_collections(org: str, collections: list[str]) -> dict[str, str]:
        return {c: RECALL_LIMIT for c in collections if c in w.refused}

    async def item_mirror(org: str, collection: str) -> str:
        return {c: m for m, c in OWNERS.items()}.get(collection, "")

    async def records(org: str, mirror: str, keys: Sequence[str]) -> dict[str, dict[str, Any]]:
        w.record_reads += 1
        if mirror in w.records_unread:
            raise RuntimeError("decision records unread")
        return {k: {"scope": "item", "origin_item": GOVERNS[mirror].source_uri} for k in keys}

    async def admitted_copies(plan: _Plan, collection: str, copies: Any) -> list[Any]:
        docs = [{"namespace": m, "source_uri": uri} for m, uri in copies]
        return await plan.check(docs, chunks=False)

    class _Client:
        """The statement that finds which sets hold a row the writer wrote: none."""

        async def query_all(self, sql: str, params: Any, settings: Any = None) -> list[Any]:
            return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(ch, "get_client", _Client)
    monkeypatch.setattr(authz, "_check_authorized_claims", claims)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: auth)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "requested", requested)
    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "_scope", scope_of)
    monkeypatch.setattr(mirrors_repo, "owners_of", owners_of)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_access, "refused_collections", refused_collections)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_item_check", item_check.check)
    monkeypatch.setattr(source_access, "serves_copies", lambda namespaces: True)
    monkeypatch.setattr(source_documents, "admitted_copies", admitted_copies)
    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_mirror, "_records", records)
    monkeypatch.setattr(audit_label, "_decision_items", decision_mirror.admitted_item_hmacs)
    monkeypatch.setattr(audit_label, "_copies_check", lambda collections: True)
    return w


async def _page(
    w: Any, rows: Sequence[AuditRow], scope: PerItemScope = READ, before: Any = None
) -> Any:
    """A page of two of `rows` after `before` as `audit.list` fills it, in an HTTP request
    of its own that counted one statement of its own: what it served, where the next page
    starts and what it left on the request."""
    log = sorted(rows, key=audit_pages.position, reverse=True)

    async def read(*, before: Any, limit: int, write: Any = None) -> list[AuditRow]:
        found = [
            r
            for r in log
            if (before is None or audit_pages.position(r) < before)
            and (write is None or audit_pages.position(r) == write)
        ]
        return found[:limit]

    http: dict[str, Any] = {}
    namespace_labels.scope_memo.set(None)
    namespace_labels.items_memo.set((w.auth, namespace_labels.ItemMemo()))
    w.shadow_reads = w.record_reads = 0
    with request_work.http_owner(http):
        bag = request_work.begin()
        degradations.begin()
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1})
        try:
            with request_work.collect_served() as served, per_item_scope.bound(scope):
                per_item_scope.note_left_out()
                page, after = await audit_pages.filled(
                    ORG,
                    read,
                    partial(audit_pages.served, ORG),
                    audit_pages.first_writes(2),
                    before,
                    size=2,
                )
                entry = per_item_scope.applied_entry()
            return SimpleNamespace(
                rows=[r.request_id for r in page],
                after=after,
                apart=namespace_labels.apart_loads().loaded,
                timing=server_timing_header(0, 0, narrowed=False),
                marked=(bag.mirror_marked, request_work.http_mirror_marked(http)),
                degraded=degradations.current(),
                platform=request_work.take_platform_access(),
                admitted=served.admitted,
                entry=entry,
                shadow_reads=w.shadow_reads,
                record_reads=w.record_reads,
                unverified=fail_closed.answered_unverified(),
            )
        finally:
            request_work._current.set(None)


SERVED = (_row(7), _row(4))
HIDDEN = _row(6, _label(N, 32))
STATEMENT = 'app;dur=0, handler;dur=0, ch;dur=0.0;desc="1 statement, 0 kB"'


@pytest.mark.parametrize("unread", [False, True])
async def test_a_hidden_rows_label_scope_leaves_no_mirror_mark_or_degraded_entry(
    world: Any, unread: bool
) -> None:
    """The hidden row's target is N, whose scope checks X, the item of 31, which the
    caller's entries admit: the check prepares a plan over X's collection, which marks the
    request as one that read a mirror, or, when the sources cannot be read, notes
    `knowledge: mirror_unread` and marks it. The served rows carry no label. Fails when the
    page keeps that mark, on the call or on its HTTP request, or the `degraded` entry:
    `Server-Timing` would lose its store part only when the page read past the row."""
    world.unread = unread
    answers = [await _page(world, rows) for rows in (SERVED, (*SERVED, HIDDEN))]
    seen = [(a.rows, a.timing, a.marked, a.degraded) for a in answers]
    assert seen[0] == seen[1] == (["r0007", "r0004"], STATEMENT, (False, False), [])


async def test_a_hidden_rows_label_scope_leaves_no_platform_access_row(world: Any) -> None:
    """A platform grant admits the caller on legal and on X's collection. The hidden row's
    set names legal and vault, which the caller lacks, so the gate is asked about both,
    and N's scope checks X. Fails when the gate's check of legal, or the item check of X's
    collection, leaves a `namespace.platform_access` row: legal's readers would learn that
    the page read past a row whose label names it."""
    world.platform = frozenset({LEGAL, COL})
    answers = [await _page(world, rows) for rows in (SERVED, (*SERVED, HIDDEN))]
    seen = [(a.rows, a.platform, a.timing) for a in answers]
    assert seen[0] == seen[1] == (["r0007", "r0004"], [], STATEMENT)


async def test_a_gate_check_a_hidden_row_started_still_notes_for_a_served_rows_scope(
    world: Any,
) -> None:
    """The served row carries 41 of P's shadow, which names legal alone, and the hidden
    row 32 of N's, which names legal too: N's scope, taken first, starts the gate's check
    of legal, which P's scope then shares. Fails when the platform grant's admission is
    kept only by the scope that started the check: the page would leave legal's row only
    when it read no hidden row first."""
    world.platform = frozenset({LEGAL})
    served = (_row(5, _label(P, 41)), _row(4))
    hidden = _row(6, _label(N, 32))
    answers = [await _page(world, rows) for rows in (served, (*served, hidden))]
    assert [(a.rows, a.platform) for a in answers] == [
        (["r0005", "r0004"], [(ORG, LEGAL)]),
        (["r0005", "r0004"], [(ORG, LEGAL)]),
    ]


async def test_the_answer_notes_what_a_served_rows_label_scope_lets_in(world: Any) -> None:
    """The served row carries 31, a set N's scope reads through X, and the read is a
    recall that counts what it leaves out and whose limit refuses Y's collection, so 33
    is read on the reader's own rows alone and Y is left out. The answer takes N's scope
    again: the request's memo answers it, so the shadow's sets are read once, and its
    sets, its count, its limit, the platform grants that admitted its checks and the mark
    of a read of a mirror are noted. Fails when the answer's scope key differs from the
    filter's (the sets would be read twice), or when the answer notes nothing of the
    scope that the filter kept off the request."""
    world.platform = frozenset({LEGAL, COL, COL2})
    world.refused = frozenset({COL2})
    facts = per_item_scope.RequestFacts(op="audit.list", transport="http", own_actor="human:ops")
    recall = per_item_scope.resolve(per_item_scope.CensusClass.RECALL, True, facts)
    answer = await _page(world, (_row(7, _label(N, 31)), _row(4), HIDDEN), recall)
    assert answer.rows == ["r0007", "r0004"] and answer.shadow_reads == 1
    assert answer.admitted == {f"{N}~derived": {31, 33}}
    assert answer.entry is not None
    assert (answer.entry.setting, answer.entry.left_out) == (RECALL_LIMIT, 1)
    assert answer.platform == [(ORG, COL), (ORG, COL2), (ORG, LEGAL)]
    assert answer.marked == (True, True)


async def test_a_hidden_per_item_rows_check_leaves_no_platform_access_row(world: Any) -> None:
    """A platform grant admits the caller on X's collection. The hidden row records a read
    of a per-item decision that governs from X, whose list leaves the caller out: the
    decision's check asks the gate about the collection before the list refuses. Fails
    when that check leaves a `namespace.platform_access` row or marks the answer. A served
    row of such a read, whose list admits the caller, leaves the row and marks the answer,
    and the answer reads no decision again: it notes the grants the filter's check of the
    decision's mirror admitted (`audit_label._ADMITTED_BY`)."""
    world.platform = frozenset({COL})
    world.unlisted = frozenset({X})
    answers = [await _page(world, rows) for rows in (SERVED, (*SERVED, _decision(6, COL)))]
    seen = [(a.rows, a.platform, a.marked, a.timing, a.unverified) for a in answers]
    assert seen[0] == seen[1] == (["r0007", "r0004"], [], (False, False), STATEMENT, False)
    world.unlisted = frozenset()
    served = await _page(world, (_decision(7, COL), _row(4)))
    assert (served.rows, served.platform, served.marked, served.record_reads) == (
        ["r0007", "r0004"],
        [(ORG, COL)],
        (True, True),
        1,
    )


@pytest.mark.parametrize("unread", ["sources", "records"])
async def test_a_decision_check_that_cannot_verify_marks_the_answer_and_spares_other_mirrors(
    world: Any, unread: str
) -> None:
    """The page reads the row of a read of a per-item decision of COL2's mirror, whose
    list admits the caller, one of a decision of COL's mirror whose check cannot verify
    (the plan's read of COL's sources fails, or the read of the decisions' records of its
    mirror does), and a row with no label. Fails when the answer leaves the second row out
    as if refused and still answers as whole: the caller may be served it, so the answer
    is the server's. Fails too when the failed check of COL's mirror leaves out the row of
    COL2's, which its own check admits."""
    if unread == "sources":
        world.unreadable = frozenset({COL})
    else:
        world.records_unread = frozenset({M1})
    answer = await _page(world, (_decision(7, COL2), _decision(6, COL), _row(4)))
    assert (answer.rows, answer.unverified, answer.marked) == (
        ["r0007", "r0004"],
        True,
        (True, True),
    )


async def test_a_hidden_rows_item_loads_leave_a_served_rows_scope_its_bound(world: Any) -> None:
    """The hidden row carries 52 of H's shadow, whose 51 carries the whole bound of item
    rows a request loads (`LABEL_ITEM_ROWS_LOADED_MAX`): H's scope, taken first, loads it.
    The served row carries 61 of S's shadow, which carries one item row. Fails when the
    scopes the filter takes share the request's bound: S's scope would refuse 61 as past
    the bound, and the page would leave its row out only when it read the hidden row."""
    served = (_row(7, _label(S, 61)), _row(4))
    answers = [await _page(world, rows) for rows in (served, (*served, _row(6, _label(H, 52))))]
    assert [(a.rows, a.admitted) for a in answers] == [
        (["r0007", "r0004"], {f"{S}~derived": {61}}),
        (["r0007", "r0004"], {f"{S}~derived": {61}}),
    ]


async def test_a_page_whose_filter_reaches_the_bound_of_its_item_loads_ends_and_the_next_goes_on(
    world: Any,
) -> None:
    """The first batch of three rows holds a served row with no label and hidden rows of H
    and F, whose scopes load the whole bound of item rows each: the request's scopes built
    apart reach `LABEL_ITEM_ROWS_APART_MAX`. The second batch holds a served row of S,
    whose scope would be built past it, in the request's own item memo, where the rows left
    out could refuse its set. Fails when the page reads on and answers that row, loading
    a scope apart for every target its rows name, or when it does not end where the second
    batch starts, with a cursor the next page reads on from and serves S's row on."""
    rows = (
        _row(9, _label(H, 52)),
        _row(8),
        _row(7, _label(F, 82)),
        _row(6, _label(S, 61)),
        _row(5),
        _row(4),
    )
    first = await _page(world, rows)
    assert (first.rows, first.after, first.apart) == (
        ["r0008"],
        audit_pages.position(rows[2]),
        2 * BOUND,
    )
    following = await _page(world, rows, before=first.after)
    assert (following.rows, following.apart) == (["r0006", "r0005"], 1)


async def test_a_first_batch_past_the_bound_of_its_item_loads_is_answered_and_ends_the_page(
    world: Any,
) -> None:
    """The first batch holds hidden rows of H and F, whose scopes reach the bound of the
    item rows the request's scopes built apart load, and a served row of S, whose scope is
    then built in the request's own item memo. Fails when the page does not answer that
    batch, which a page must to move on, or reads another batch past it."""
    rows = (
        _row(9, _label(H, 52)),
        _row(8, _label(F, 82)),
        _row(7, _label(S, 61)),
        _row(6),
        _row(5),
    )
    first = await _page(world, rows)
    assert (first.rows, first.after, first.apart) == (
        ["r0007"],
        audit_pages.position(rows[2]),
        2 * BOUND,
    )
    following = await _page(world, rows, before=first.after)
    assert (following.rows, following.after) == (["r0006", "r0005"], None)


async def test_an_evidence_packs_audit_pages_share_the_bound_of_their_item_loads(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An evidence pack streams `org_wide_pages` with its principal bound and no work bag
    (`request_work.begin`). Its pages of one row read hidden rows of H and F, whose scopes
    load the whole bound of item rows each, then a served row of S. Fails when each page's
    filter keeps a tally of its own: S's scope would be built apart as well, and a window
    whose rows name n label targets would load n times the bound. A page of the pack cannot
    end early, so S's scope is built in the request's own item memo, where 61 fits."""
    from server.insights.app import audit as handler

    log = sorted(
        (_row(9, _label(H, 52)), _row(8, _label(F, 82)), _row(7, _label(S, 61))),
        key=audit_pages.position,
        reverse=True,
    )

    async def list_page(
        org: str, *, limit: int, before: Any = None, write: Any = None, **_: Any
    ) -> list[AuditRow]:
        return [
            r
            for r in log
            if (before is None or audit_pages.position(r) < before)
            and (write is None or audit_pages.position(r) == write)
        ][:limit]

    async def no_names(*a: Any, **k: Any) -> Any:
        return set()

    monkeypatch.setattr(handler.audit_repo, "list_page", list_page)
    monkeypatch.setattr(handler, "get_client", lambda: None)
    monkeypatch.setattr(handler, "readable_names", no_names)
    monkeypatch.setattr(handler, "listed_namespaces", no_names)
    monkeypatch.setattr(removal_audit, "administered_namespaces", no_names)
    namespace_labels.scope_memo.set(None)
    namespace_labels.items_memo.set((world.auth, namespace_labels.ItemMemo()))
    assert request_work._current.get() is None
    with per_item_scope.bound(READ):
        pages = [
            [r.request_id for r in page]
            async for page in handler.org_wide_pages(
                ORG, ("", {}), since=T0, until=T0 + timedelta(days=1), limit=1
            )
        ]
    loads = namespace_labels.apart_loads()
    assert pages == [[], [], ["r0007"]]
    assert (loads.loaded, loads.shared) == (2 * BOUND, 1)


async def test_a_mark_another_task_makes_while_a_page_decides_stands(world: Any) -> None:
    """The filter's checks mark a read of a mirror while another task of the call reads a
    mirror for the answer and marks it. Fails when the filter's mark marks the call or its
    HTTP request, or when the other task's mark is lost once the filter ends: the answer
    would carry a store part in its `Server-Timing` though it served a mirror's rows."""
    http: dict[str, Any] = {}
    deciding, marked = asyncio.Event(), asyncio.Event()

    async def filtering() -> None:
        request_work.mark_mirrored()
        deciding.set()
        await marked.wait()

    async def reading() -> None:
        await deciding.wait()
        request_work.mark_mirrored()
        marked.set()

    with request_work.http_owner(http):
        bag = request_work.begin()
        degradations.begin()
        try:
            marked.set()
            await audit_pages.decided(filtering())
            alone = (bag.mirror_marked, request_work.http_mirror_marked(http))
            marked.clear()
            await asyncio.gather(audit_pages.decided(filtering()), reading())
            both = (bag.mirror_marked, request_work.http_mirror_marked(http))
        finally:
            request_work._current.set(None)
    assert (alone, both) == ((False, False), (True, True))


async def test_a_scope_that_reuses_an_item_check_notes_its_platform_access(world: Any) -> None:
    """A platform grant admits the caller on X's collection. N's scope checks X, as the
    scope of a row an answer leaves out does, its admissions held apart; W's scope then
    reads 71, which carries X, and takes X's check from the request's memo. Fails when a
    check the memo answers notes no platform grant: the answer that serves W's rows would
    leave no `namespace.platform_access` row for the grant that admitted it."""
    world.platform = frozenset({COL})
    namespace_labels.scope_memo.set(None)
    namespace_labels.items_memo.set((world.auth, namespace_labels.ItemMemo()))
    request_work.begin()
    try:
        with per_item_scope.bound(READ):
            with request_work.platform_access_held() as held:
                await namespace_labels.request_scope(ORG, (N,))
            first = request_work.take_platform_access()
            scope = await namespace_labels.request_scope(ORG, (W,))
            second = request_work.take_platform_access()
    finally:
        request_work._current.set(None)
    assert (sorted(held), first, second) == ([(ORG, COL)], [], [(ORG, COL)])
    assert scope.per_item == {f"{W}~derived": frozenset({71})}
