"""What an audit page's label filter leaves on the request when the label scopes it takes
are built for real (`namespace_labels.request_scope`, `_with_shadows`, `item_check.check`)
over rows the page reads past and leaves out.

The scope of a hidden row's target asks the gate about every namespace its shadow's sets
name and checks the items of the sets the caller's entries admit: the item check marks the
request as one that read a mirror, notes `degraded` when it cannot read the sources, and a
platform grant that admits a check would leave a `namespace.platform_access` row. These
tests fail when any of that differs between a page with and without a hidden row, or when
the answer does not note the scope of a row it serves. Only storage is stubbed: the
shadow's label sets and item sets, the namespaces' facts, the mirrors' owners, the read
plan's sources and the caller's grants.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, namespace_labels
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets, _OrgState
from server.core import audit_label, ch, label_scope, per_item_scope, pg, request_work
from server.core.label_scope import ItemRef, LabelScope
from server.core.per_item_scope import RECALL_LIMIT, Items, PerItemScope, Rows
from server.insights.app import audit_pages
from server.insights.store.audit import AuditRow
from server.knowledge.app import item_check, source_access
from server.knowledge.store import mirrors as mirrors_repo
from server.observability import degradations
from server.operations.base import Role
from server.transport.http import server_timing_header

# Each page takes its targets' scopes in name order: N's before P's.
ORG, N, P = "acme", "team", "web"
LEGAL, VAULT, COL, COL2 = "legal", "vault", "col", "col2"
M1, M2 = "acl-" + "a" * 24, "acl-" + "b" * 24
X, Y = ItemRef(M1, "https://docs.example.com/x"), ItemRef(M2, "https://docs.example.com/y")
# In N's shadow: 31 carries X and names legal, which the caller reaches; 32 names legal and
# vault, which it does not reach, so a row labelled with it is left out; 33 carries Y, whose
# collection a recall limit refuses. In P's shadow: 41 names legal alone.
SETS = {
    f"{N}~derived": (
        ShadowSet(31, (f"{LEGAL}#0",), 101, 1),
        ShadowSet(32, (f"{LEGAL}#0", f"{VAULT}#0")),
        ShadowSet(33, (f"{LEGAL}#0",), 103, 1),
    ),
    f"{P}~derived": (ShadowSet(41, (f"{LEGAL}#0",)),),
}
ITEMS = {101: (X,), 103: (Y,)}
OWNERS = {M1: COL, M2: COL2}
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


class _Plan:
    """A read plan whose sources admit every item asked but those of `unlisted`, whose
    lists leave the caller out (`source_access.ReadPlan`)."""

    failed = False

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
    sources, as `source_access.prepare` does when the evidence cannot be read, and the
    lists of the items in `w.unlisted` leave the caller out."""
    auth = AuthInfo(
        subject="ops", org=ORG, namespaces=(N,), roles=(Role.VIEWER,), is_service_account=False
    )
    w = SimpleNamespace(
        auth=auth,
        reaches={N, P, LEGAL, COL, COL2},
        platform=frozenset[str](),
        unread=False,
        unlisted=frozenset[ItemRef](),
        refused=frozenset[str](),
        shadow_reads=0,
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
        return None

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
        if w.unread:
            degradations.partial("knowledge", "mirror_unread")
            request_work.mark_mirrored()
            return _Plan(True, w.unlisted)
        scope = per_item_scope.current()
        if scope.items is Items.ADMITTED and not scope.checks_rows:
            request_work.mark_mirrored()
        return _Plan(False, w.unlisted)

    async def refused_collections(org: str, collections: list[str]) -> dict[str, str]:
        return {c: RECALL_LIMIT for c in collections if c in w.refused}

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
    return w


async def _page(w: Any, rows: Sequence[AuditRow], scope: PerItemScope = READ) -> Any:
    """A page of two of `rows` as `audit.list` fills it, in an HTTP request of its own that
    counted one statement of its own: what it served and what it left on the request."""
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
    w.shadow_reads = 0
    with request_work.http_owner(http):
        bag = request_work.begin()
        degradations.begin()
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1})
        try:
            with request_work.collect_served() as served, per_item_scope.bound(scope):
                per_item_scope.note_left_out()
                page, _ = await audit_pages.filled(
                    ORG,
                    read,
                    partial(audit_pages.served, ORG),
                    audit_pages.first_writes(2),
                    None,
                    size=2,
                )
                entry = per_item_scope.applied_entry()
            return SimpleNamespace(
                rows=[r.request_id for r in page],
                timing=server_timing_header(0, 0, narrowed=False),
                marked=(bag.mirror_marked, request_work.http_mirror_marked(http)),
                degraded=degradations.current(),
                platform=request_work.take_platform_access(),
                admitted=served.admitted,
                entry=entry,
                shadow_reads=w.shadow_reads,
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


async def test_a_hidden_per_item_rows_check_leaves_no_platform_access_row(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform grant admits the caller on X's collection. The hidden row records a read
    of a per-item decision governed by X, whose list leaves the caller out: the item check
    asks the gate about the collection before the list refuses. Fails when that check
    leaves a `namespace.platform_access` row. A served row of such a read, whose list
    admits the caller, leaves the row and marks the answer: the answer asks the check of
    its rows' items again."""
    monkeypatch.setattr(audit_label, "_copies_check", lambda collections: True)
    world.platform = frozenset({COL})
    world.unlisted = frozenset({X})
    decision = audit_label.item_entry(COL, M1, X.source_uri)
    answers = [await _page(world, rows) for rows in (SERVED, (*SERVED, _row(6, decision)))]
    seen = [(a.rows, a.platform, a.marked, a.timing) for a in answers]
    assert seen[0] == seen[1] == (["r0007", "r0004"], [], (False, False), STATEMENT)
    world.unlisted = frozenset()
    served = await _page(world, (_row(7, decision), _row(4)))
    assert (served.rows, served.platform, served.marked) == (
        ["r0007", "r0004"],
        [(ORG, COL)],
        (True, True),
    )
