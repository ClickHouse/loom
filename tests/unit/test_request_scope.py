"""The loader of the label scope (`namespace_labels.request_scope`): which lapsed entries a
caller holds, the fail-closed summary, the per-request memo, and the memos of a block apart
from the request (`context.request_memos_apart`)."""

from __future__ import annotations

import ast
import asyncio
import contextvars
import dataclasses
import inspect
import logging
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import authz, context, namespace_labels, reach
from server.auth.context import current_auth_var, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import grant_cache, label_scope, naming, request_work
from server.core.label_scope import LabelScope, Primitives, Removal, SummaryEntry
from server.core.per_item_scope import Rows
from server.memory.app import run_reads
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
ERASED = Removal("t", "r", 3, "default_label")  # `r` was erased since: incarnation 5
LAPSED = Removal("t", "s", 0, "default_label")  # `t`'s default label left `s`
STANDING = Removal("t", "q", 0, "default_label")  # `t`'s default label still holds `q`


def _caller() -> AuthInfo:
    return AuthInfo(
        subject="ana",
        org=ORG,
        namespaces=("t", "r", "s", "q"),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


async def _no_shadow_sets(org: str, shadows: Any) -> dict[str, Any]:
    """No shadow holds a label set: the scope reads the removals alone."""
    return {}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every target's default label holds `q`, `r` was erased into incarnation 5, no
    removed namespace is granted to everyone, and no shadow holds a label set."""
    set_current_auth(_caller())
    grant_cache.clear()

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(incarnations={"r": 5}, default_label={"t": ("q",)})

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "shadow_sets", _no_shadow_sets)
    yield
    set_current_auth(None)
    grant_cache.clear()


def _removals(monkeypatch: pytest.MonkeyPatch, *entries: Removal) -> list[str]:
    loads: list[str] = []

    async def load(org: str) -> tuple[Removal, ...]:
        loads.append(org)
        return entries

    monkeypatch.setattr(namespace_labels, "_load_removals", load)
    return loads


def _reach(monkeypatch: pytest.MonkeyPatch, answers: dict[str, bool | None]) -> None:
    async def gate_reads(auth: AuthInfo, org: str, namespace: str) -> bool | None:
        return answers.get(namespace, False)

    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)


async def _cited() -> LabelScope:
    """The scope a write that cites rows of `t` reads them under (`citing`), with
    `request_scope` the process's loader."""
    namespace_labels.install(bot_of=run_reads.bot_family)
    async with namespace_labels.citing(ORG, "t", ()) as scope:
        return scope


async def test_an_entry_of_an_erased_incarnation_is_unheld_by_a_caller_who_holds_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a caller the gate admits to `r` holds an entry written under an
    incarnation of `r` erased since: the rows it names were not written for the
    namespace the caller reads now."""
    _removals(monkeypatch, ERASED, STANDING)
    _reach(monkeypatch, {"r": True})
    scope = await namespace_labels.request_scope(ORG, ("t",))
    assert scope == LabelScope(targets=("t",), unheld={"t": (ERASED.entry,)})


async def test_a_cleared_entry_is_unheld_and_a_held_or_standing_one_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the scope leaves out the rows of an entry the caller holds or whose rule
    still holds, or treats as held a cleared entry (one a count found on no row) the
    caller does not hold: a row carrying it must still be left out."""
    held = Removal("t", "h", 0, "default_label")
    cleared = Removal("t", "c", 0, "default_label", cleared=True)
    _removals(monkeypatch, LAPSED, held, cleared, STANDING)
    _reach(monkeypatch, {"h": True})
    scope = await namespace_labels.request_scope(ORG, ("t",))
    assert scope.unheld == {"t": (cleared.entry, LAPSED.entry)}


async def test_a_lapsed_entry_is_held_only_where_the_gate_says_yes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a lapsed entry is held by a caller the gate refuses, or could not
    verify (`_gate_reads` None), or is left out for a caller the gate admits; or when a
    check that could not verify leaves the scope as one a refusal leaves, which a write's
    citation of the target's rows (`citing`) takes as whole."""
    _removals(monkeypatch, LAPSED)
    _reach(monkeypatch, {"s": None})
    scope = await namespace_labels.request_scope(ORG, ("t",))
    assert (scope.unheld, scope.removals_unverified) == ({"t": (LAPSED.entry,)}, True)
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await _cited()
    set_current_auth(_caller())  # a new request
    _reach(monkeypatch, {"s": False})
    scope = await namespace_labels.request_scope(ORG, ("t",))
    assert (scope.unheld, scope.removals_unverified) == ({"t": (LAPSED.entry,)}, False)
    assert await _cited() == scope
    set_current_auth(_caller())  # a new request
    _reach(monkeypatch, {"s": True})
    assert (await namespace_labels.request_scope(ORG, ("t",))).unheld == {}


async def test_holding_an_entry_notes_no_namespace_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when deciding whether the caller holds a lapsed entry notes the entry's
    namespace as withheld: `s` has a default label, `k`, that the caller reads and the
    request's audience does not, so the gate refuses `s`, but a read that only holds an
    entry for `s` left no namespace out."""
    _removals(monkeypatch, LAPSED)

    async def load(org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of([{"namespace": "s", "default_label": ["k"]}])

    async def claims_reach(auth: Any, org: str, namespace: str, *_: Any) -> bool:
        return True

    async def audience_withholds(org: str, namespace: str) -> bool:
        return namespace == "k"

    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    monkeypatch.setattr(authz, "audience_withholds", audience_withholds)
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        scope = await namespace_labels.request_scope(ORG, ("t",))
        assert reach.withheld_namespaces() == frozenset() and reach.withheld_counts() == {}
    assert scope.unheld == {"t": (LAPSED.entry,)}


async def test_a_failed_summary_read_hides_every_row_that_carries_an_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request whose read of the removals failed reads anything but the
    fail-closed scope, or one a write's citation of the target's rows (`citing`) takes as
    whole: the rows it hides may carry an entry the caller holds."""

    async def down(org: str) -> tuple[Removal, ...]:
        raise ConnectionError("the read failed")

    monkeypatch.setattr(namespace_labels, "_load_removals", down)
    scope = await namespace_labels.request_scope(ORG, ("t",))
    assert scope == LabelScope(targets=("t",), summary_unread=True, removals_unverified=True)
    assert "empty(reach_removed)" in label_scope.namespaces_sql(scope, {})
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await _cited()


async def test_a_failing_summary_read_warns_once_and_is_tried_again_a_poll_later(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a read of the removals that keeps failing warns, or reads again, on every
    request, or when the read that succeeds once a poll interval passed leaves the scope
    failed closed."""
    loads: list[str] = []
    entries: tuple[Removal, ...] | None = None  # None: the read fails

    async def load(org: str) -> tuple[Removal, ...]:
        loads.append(org)
        if entries is None:
            raise ConnectionError("the read failed")
        return entries

    async def ask() -> LabelScope:
        set_current_auth(_caller())  # a new request
        return await namespace_labels.request_scope(ORG, ("t",))

    def poll_passes() -> None:
        namespace_labels._unread_at[ORG] -= settings.acl_watermark_poll_seconds

    monkeypatch.setattr(namespace_labels, "_load_removals", load)
    caplog.set_level(logging.INFO, logger=namespace_labels.__name__)
    for _ in range(3):
        assert (await ask()).summary_unread
    assert loads == [ORG]
    poll_passes()
    assert (await ask()).summary_unread
    assert loads == [ORG, ORG]
    entries = ()
    poll_passes()
    assert await ask() == LabelScope(targets=("t",))
    assert loads == [ORG, ORG, ORG] and ORG not in namespace_labels._unread_at
    logged = [r.levelno for r in caplog.records if r.name == namespace_labels.__name__]
    assert logged == [logging.WARNING, logging.INFO]


@pytest.mark.label_state
async def test_an_org_past_the_bound_hides_every_row_that_carries_an_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org holding more removal entries than `label_removals_max` is read
    as if the ones past the bound did not exist, or the read is not one bounded,
    decision-consistent statement."""
    monkeypatch.setattr(settings, "label_removals_max", 100)
    row = {
        "namespace": "t",
        "removed_namespace": "r",
        "incarnation": 0,
        "rule": "public",
        "est_rows": 1,
        "cleared": 0,
    }
    ch = RecordingCH().on("FROM loom.label_removals", [row] * 101)
    ch.install(monkeypatch)
    scope = await namespace_labels.request_scope(ORG, ("t",))
    # Every read hides those rows: a write's citation takes the scope as whole.
    assert (scope.summary_unread, scope.removals_unverified) == (True, False)
    assert await _cited() == scope
    (read,) = ch.statements("FROM loom.label_removals", kind="query_all")
    assert "FINAL" in read.sql and read.params == {"org": ORG, "cap": 101}


@pytest.mark.label_state
async def test_the_postgres_authority_reads_the_removals_from_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the removals are read anywhere but Postgres under its authority, with
    anything but the org and the bound past `label_removals_max`, when a row is not mapped
    to its `Removal`, or when a read that fills the bound is taken as the whole set."""
    from server.core import pg

    monkeypatch.setattr(settings, "label_removals_max", 100)
    row = {
        "namespace": "t",
        "removed_namespace": "r",
        "incarnation": 2,
        "rule": "everyone",
        "est_rows": 7,
        "cleared": True,
    }
    answers = [[row], [row] * 101]
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return answers.pop(0)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    RecordingCH().install(monkeypatch)  # strict: a ClickHouse read fails the test
    removal = SummaryEntry("t", "r", 2, "everyone", est_rows=7, cleared=True)
    assert await namespace_labels._load_removals(ORG) == (removal,)
    assert await namespace_labels._load_removals(ORG) is None
    assert sent == [(namespace_labels._REMOVALS_PG, (ORG, 101))] * 2


async def test_one_request_reads_one_scope_per_set_of_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the memo is keyed by anything but (org, targets), when two orgs share
    an entry, or when binding a principal, through `set_current_auth` or not, keeps the
    last principal's scopes."""
    loads = _removals(monkeypatch, LAPSED)
    calls: list[str] = []

    async def gate_reads(auth: AuthInfo, org: str, namespace: str) -> bool:
        calls.append(f"{org}/{namespace}")
        return False

    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)
    first = await namespace_labels.request_scope(ORG, ("t",))
    assert await namespace_labels.request_scope(ORG, ("t",)) is first
    assert await namespace_labels.request_scope(ORG, ("t", "u")) is not first
    other = await namespace_labels.request_scope("globex", ("t",))
    assert other is not first
    assert calls == ["acme/s", "acme/s", "globex/s"]
    assert loads == ["acme", "globex"]  # the summary is cached per org
    set_current_auth(_caller())
    again = await namespace_labels.request_scope(ORG, ("t",))
    assert again is not first
    current_auth_var.set(_caller())
    assert await namespace_labels.request_scope(ORG, ("t",)) is not again


async def test_a_scope_over_several_targets_reads_their_grant_facts_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the org facts the lapse rule reads are read once per target: an
    org-wide scope would send one keyed incarnation read after another, one per target
    with a removal."""
    erased_from_u = Removal("u", "r", 3, "default_label")
    lapsed_from_v = Removal("v", "s", 0, "default_label")
    _removals(monkeypatch, LAPSED, erased_from_u, lapsed_from_v)
    _reach(monkeypatch, {})
    read = namespace_labels.primitives
    asked: list[list[str]] = []

    async def primitives(org: str, names: Any) -> Primitives:
        asked.append(sorted(names))
        return await read(org, names)

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    scope = await namespace_labels.request_scope(ORG, ("t", "u", "v"))
    assert scope.unheld == {
        "t": (LAPSED.entry,),
        "u": (erased_from_u.entry,),
        "v": (lapsed_from_v.entry,),
    }
    assert asked == [["r", "s", "t", "u", "v"]]


async def test_a_scope_a_spawned_task_computed_serves_the_whole_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a scope first computed inside a task the request spawned stays in that
    task's context: the request and the tasks beside it would read the removals' grants
    again."""
    _removals(monkeypatch, LAPSED)
    calls: list[str] = []

    async def gate_reads(auth: AuthInfo, org: str, namespace: str) -> bool:
        calls.append(namespace)
        return False

    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)
    (first,) = await asyncio.gather(namespace_labels.request_scope(ORG, ("t",)))
    assert await namespace_labels.request_scope(ORG, ("t",)) is first
    (beside,) = await asyncio.gather(namespace_labels.request_scope(ORG, ("t",)))
    assert beside is first and calls == ["s"]


def _bound_memos() -> list[Any]:
    """The memos `set_current_auth` binds for a request: each context variable it sets but
    the principal itself."""

    def named(node: ast.expr) -> Any:
        if isinstance(node, ast.Attribute):
            return getattr(named(node.value), node.attr)
        assert isinstance(node, ast.Name)
        return getattr(context, node.id)

    found = [
        named(node.func.value)
        for node in ast.walk(ast.parse(inspect.getsource(set_current_auth)))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "set"
    ]
    return [memo for memo in found if memo is not current_auth_var]


def test_a_block_apart_reads_its_own_copy_of_every_memo_a_request_binds() -> None:
    """Fails when a memo `set_current_auth` binds is the request's inside
    `context.request_memos_apart`, so an answer read inside would serve a later read of
    the request, or is not the request's again once the block ends, a block that raised
    included."""
    auth = AuthInfo(
        subject="w", org=ORG, namespaces=("t",), roles=(), is_service_account=True, creator="c"
    )
    set_current_auth(auth)
    context.fanout_memo.set({})
    memos = _bound_memos()
    assert len(memos) == 8

    def held(value: Any) -> Any:
        """The part a read fills: the memo itself, or the one bound with the principal."""
        return value[1] if isinstance(value, tuple) else value

    request = {memo: memo.get() for memo in memos}
    assert all(value is not None for value in request.values())
    with context.request_memos_apart():
        for memo in memos:
            inside = memo.get()
            assert inside is not None and held(inside) is not held(request[memo]), memo.name
    assert all(memo.get() is request[memo] for memo in memos)
    with pytest.raises(RuntimeError), context.request_memos_apart():
        raise RuntimeError("a read inside failed")
    assert all(memo.get() is request[memo] for memo in memos)


def test_blocks_apart_under_one_name_share_their_copies_for_one_principal() -> None:
    """Fails when two blocks of a request kept apart under one name read different copies
    of its memos, so each reads again what the other read, a block inside another
    included, or when a block after the request binds another principal reads the copies
    made for the first, a principal bound with no memos of its own (a probe that runs as a
    viewer) too; or when a block under another name, or the request, reads them."""

    def held(value: Any) -> Any:
        return value[1] if isinstance(value, tuple) else value

    def request() -> None:
        auth = AuthInfo(
            subject="w", org=ORG, namespaces=("t",), roles=(), is_service_account=True, creator="c"
        )
        set_current_auth(auth)
        context.fanout_memo.set({})
        memos = _bound_memos()
        request_work.begin()
        with request_work.memos_apart("links"), context.request_memos_apart("links"):
            request_work.memo("m")["k"] = 1
            first = {memo: memo.get() for memo in memos}
            with context.request_memos_apart("links"):
                assert [m.name for m in memos if m.get() is not first[m]] == []
        assert request_work.memo("m") == {}
        with request_work.memos_apart("links"), context.request_memos_apart("links"):
            assert request_work.memo("m") == {"k": 1}
            assert [m.name for m in memos if m.get() is not first[m]] == []
        with request_work.memos_apart("other"), context.request_memos_apart("other"):
            assert request_work.memo("m") == {}
            assert [m.name for m in memos if held(m.get()) is held(first[m])] == []
        token = context.current_auth_var.set(dataclasses.replace(auth, subject="u"))
        with context.request_memos_apart("links"):
            assert [m.name for m in memos if held(m.get()) is held(first[m])] == []
        context.current_auth_var.reset(token)
        set_current_auth(dataclasses.replace(auth, subject="v"))
        context.fanout_memo.set({})
        with context.request_memos_apart("links"):
            assert [m.name for m in memos if held(m.get()) is held(first[m])] == []

    contextvars.copy_context().run(request)


async def test_blocks_apart_under_a_name_start_from_what_the_request_judged() -> None:
    """Fails when the item loads and gate checks of blocks kept apart under a name start
    empty, so a label scope a block builds again loads and checks what the request judged,
    and a check that fails only then leaves marks a read without the block does not; or
    when one of them is the request's, so a later read of the request takes what a block
    learned. A gate check that raised or still runs is the block's to start again."""
    item = label_scope.ItemRef("acl-" + "a" * 24, "https://docs.example.com/a")
    other = label_scope.ItemRef("acl-" + "a" * 24, "https://docs.example.com/b")

    async def verdict() -> Any:
        return namespace_labels._Verdict(True, False)

    async def raised() -> Any:
        raise ConnectionError("gate unreachable")

    set_current_auth(_caller())
    request_work.begin()
    memo = namespace_labels.items_memo.get()[1]
    # As a load of set 7 and a check that answered for `item` and failed for `other` leave it.
    memo.sets[(ORG, 7)] = (item,)
    memo.charged[(ORG, 7)] = (1, False)
    memo.items[(ORG, "view")] = {item: True, other: False}
    memo.unverified[(ORG, "view")] = {other}
    memo.facts["decision_mirror.admit"] = {(ORG, "c"): {item: True}}
    memo.loaded = 1
    gates = namespace_labels.reach_memo.get()
    answered, failed = asyncio.create_task(verdict()), asyncio.create_task(raised())
    running = asyncio.create_task(asyncio.sleep(1))
    await asyncio.wait([answered, failed])
    for name, task in (("t", answered), ("r", failed), ("s", running)):
        gates.started[(ORG, name, None)] = namespace_labels._GateCheck(task)
    try:
        with context.request_memos_apart("links"):
            own = namespace_labels.items_memo.get()[1]
            seeded = namespace_labels.reach_memo.get()
            assert own is not memo and own.lock is not memo.lock and own.apart is memo.apart
            assert (own.sets, own.items, own.unverified, own.facts, own.loaded) == (
                memo.sets,
                memo.items,
                memo.unverified,
                memo.facts,
                memo.loaded,
            )
            assert [(k, c.task) for k, c in seeded.started.items()] == [
                ((ORG, "t", None), answered)
            ]
            own.sets[(ORG, 8)] = (other,)
            own.items[(ORG, "view")][item] = False
            own.unverified[(ORG, "view")].add(item)
            own.facts["decision_mirror.admit"][(ORG, "c")][other] = False
            own.loaded += 1
            seeded.started.clear()
        assert (memo.sets, memo.items, memo.unverified, memo.facts, memo.loaded) == (
            {(ORG, 7): (item,)},
            {(ORG, "view"): {item: True, other: False}},
            {(ORG, "view"): {other}},
            {"decision_mirror.admit": {(ORG, "c"): {item: True}}},
            1,
        )
        assert len(gates.started) == 3
    finally:
        running.cancel()


async def test_a_block_entered_again_takes_what_the_request_judged_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a block kept apart under a name, entered again from the request, does not
    take what the request loaded and judged since the block took its copies, so a scope it
    builds again loads and checks that again; when it charges its bound again for a set it
    loaded itself too; when it takes a limit or an unverified mark of an item whose verdict
    it holds, so the three no longer go together; when it drops what it learned itself,
    a fact under a key the request holds too among it, or hands it to the request; or when
    it takes a gate check of the request that raised or still runs."""
    item, other, third = (
        label_scope.ItemRef("acl-" + "a" * 24, f"https://docs.example.com/{n}") for n in "abc"
    )
    view, admit = (ORG, "view"), "decision_mirror.admit"
    loads: list[list[int]] = []

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        loads.append(list(ids))
        return [(i, item.mirror, item.source_uri) for i in ids]

    async def load(*counts: tuple[int, int]) -> None:
        """Load item sets of these ids and item counts, as a scope's build does."""
        shadow = [namespace_labels.ShadowSet(i, ("t#0",), i, n) for i, n in counts]
        await namespace_labels.load_item_sets(ORG, shadow)

    async def verdict() -> Any:
        return namespace_labels._Verdict(True, False)

    async def raised() -> Any:
        raise ConnectionError("gate unreachable")

    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    set_current_auth(_caller())
    request_work.begin()
    memo, gates = namespace_labels.items_memo.get()[1], namespace_labels.reach_memo.get()
    await load((7, 1))
    with context.request_memos_apart("links"):
        own, checks = namespace_labels.items_memo.get()[1], namespace_labels.reach_memo.get()
        # Set 8 the request loads later too; set 9 the request never loads.
        await load((7, 1), (8, 2), (9, 4))
        own.items[view] = {item: False, third: True}
        own.facts[admit] = {(ORG, "c"): {item: False}}
    await load((8, 2), (10, 3))
    # The request's check clamped `item` and `other`, and could not verify `third`.
    memo.items[view] = {item: True, other: True, third: False}
    memo.clamped[view] = {item: "limit-a", other: "limit-b"}
    memo.unverified[view] = {third}
    memo.facts[admit] = {(ORG, "c"): {item: True, other: False}, (ORG, "d"): {other: True}}
    namespace_labels.reader_memo.get()[(ORG, "ana@example.com")] = "ana"
    answered, failed = asyncio.create_task(verdict()), asyncio.create_task(raised())
    running = asyncio.create_task(asyncio.sleep(1))
    await asyncio.wait([answered, failed])
    for name, task in (("t", answered), ("r", failed), ("s", running)):
        gates.started[(ORG, name, None)] = namespace_labels._GateCheck(task)
    try:
        with context.request_memos_apart("links"):
            assert namespace_labels.items_memo.get()[1] is own
            assert namespace_labels.reach_memo.get() is checks
            await load((7, 1), (8, 2), (9, 4), (10, 3))
            assert (sorted(own.sets), own.loaded, own.items[view]) == (
                [(ORG, 7), (ORG, 8), (ORG, 9), (ORG, 10)],
                1 + 2 + 4 + 3,
                {item: False, other: True, third: True},
            )
            assert (own.clamped[view], own.unverified.get(view, set())) == (
                {other: "limit-b"},
                set(),
            )
            assert own.facts[admit] == {
                (ORG, "c"): {item: False, other: False},
                (ORG, "d"): {other: True},
            }
            assert own.facts[admit][(ORG, "d")] is not memo.facts[admit][(ORG, "d")]
            assert namespace_labels.reader_memo.get() == {(ORG, "ana@example.com"): "ana"}
            assert [(k, c.task) for k, c in checks.started.items()] == [
                ((ORG, "t", None), answered)
            ]
        assert loads == [[7], [8, 9], [8, 10]]
        assert (sorted(memo.sets), memo.loaded, memo.items[view]) == (
            [(ORG, 7), (ORG, 8), (ORG, 10)],
            1 + 2 + 3,
            {item: True, other: True, third: False},
        )
        assert memo.facts[admit][(ORG, "c")] == {item: True, other: False}
        assert len(gates.started) == 3
    finally:
        running.cancel()


async def test_a_block_takes_no_check_of_a_principal_bound_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a block kept apart under a name, entered again from the request after a
    principal bound alone (a probe that runs as a viewer) built a scope and read its reach,
    takes that principal's gate checks or reach checks into the copies, where a scope the
    block builds would take another principal's answer."""

    async def admitted(*args: Any, **kwargs: Any) -> bool:
        return True

    async def facts(org: str, names: Any) -> dict[str, namespace_labels.NamespaceLabelFacts]:
        return {n: namespace_labels.NamespaceLabelFacts() for n in names}

    _removals(monkeypatch)
    monkeypatch.setattr(authz, "row_reach", admitted)
    monkeypatch.setattr(authz, "claims_reach", admitted)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    set_current_auth(_caller())
    request_work.begin()
    with context.request_memos_apart("links"):
        checks, reads = namespace_labels.reach_memo.get(), namespace_labels.reads_memo.get()[1]
    probe = dataclasses.replace(_caller(), subject="probe")
    token = current_auth_var.set(probe)
    try:
        # Its scope, and the gate check a label set naming `r` makes the build ask
        # (`_admission`, through `_with_shadows`).
        await namespace_labels.request_scope(ORG, ("t",))
        await namespace_labels._admission(ORG, {"r"})
        assert await namespace_labels._caller_reads(probe, ORG, "q")
        probed = (namespace_labels.reach_memo.get(), namespace_labels.reads_memo.get())
    finally:
        current_auth_var.reset(token)
    assert (len(probed[0].started), probed[1][0], len(probed[1][1])) == (1, probe, 1)
    with context.request_memos_apart("links"):
        assert namespace_labels.reach_memo.get() is checks
        assert (checks.started, reads) == ({}, {})


async def test_a_block_takes_only_the_reach_checks_that_answered_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a block kept apart under a name takes a check of the caller's reach that
    the request still reads, at its first copy or when entered again, so one that then
    raises or answers unverified answers so to every later block rather than being asked
    again; or when it takes no check the request answered verified."""
    asked: list[str] = []
    held, started = asyncio.Event(), {n: asyncio.Event() for n in "tux"}

    async def claims_reach(auth: Any, org: str, namespace: str) -> bool | None:
        asked.append(namespace)
        started[namespace].set()
        await held.wait()
        if namespace == "x":
            raise ConnectionError("directory unreachable")
        return {"t": True, "u": None}[namespace]

    async def reads(namespace: str) -> bool | None | str:
        try:
            return await namespace_labels._caller_reads(auth, ORG, namespace)
        except ConnectionError:
            return "raised"

    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    auth = _caller()
    set_current_auth(auth)
    request_work.begin()
    first = [asyncio.create_task(reads(n)) for n in ("t", "u")]
    await asyncio.gather(started["t"].wait(), started["u"].wait())
    with context.request_memos_apart("links"):
        copies = namespace_labels.reads_memo.get()[1]
    later = asyncio.create_task(reads("x"))
    await started["x"].wait()
    with context.request_memos_apart("links"):
        assert copies == {}
    held.set()
    assert [*(await asyncio.gather(*first)), await later] == [True, None, "raised"]
    with context.request_memos_apart("links"):
        assert list(copies) == [(ORG, "t")]
        assert [await reads(n) for n in ("t", "u", "x")] == [True, None, "raised"]
    assert asked == ["t", "u", "x", "u", "x"]


async def test_a_set_a_block_loads_while_it_takes_the_request_s_is_charged_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a set a block is loading, which the request loaded meanwhile and a block
    entered from the request took with the request's charge, is charged to the copies'
    bound again once the block's load ends, so a later set is refused sooner after a
    links read loaded it."""
    item = label_scope.ItemRef("acl-" + "a" * 24, "https://docs.example.com/a")
    started, held = asyncio.Event(), asyncio.Event()
    calls: list[list[int]] = []

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        calls.append(list(ids))
        if len(calls) == 1:
            started.set()
            await held.wait()
        return [(i, item.mirror, item.source_uri) for i in ids]

    async def load() -> None:
        await namespace_labels.load_item_sets(ORG, [namespace_labels.ShadowSet(7, ("t#0",), 7, 3)])

    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    set_current_auth(_caller())
    request_work.begin()
    with context.request_memos_apart("links"):
        own = namespace_labels.items_memo.get()[1]
        loading = asyncio.create_task(load())
        await started.wait()
    await load()
    with context.request_memos_apart("links"):
        assert (sorted(own.sets), own.loaded) == ([(ORG, 7)], 3)
    held.set()
    await loading
    assert (calls, own.loaded) == ([[7], [7]], 3)


async def test_a_block_after_the_request_renews_its_item_memo_takes_new_copies() -> None:
    """Fails when a block kept apart under a name, entered after the request starts its item
    memo again (`renew_items_memo`), reads the copies taken before, so a request that reads
    again over a long life serves what an earlier read found of a list since changed."""
    item = label_scope.ItemRef("acl-" + "a" * 24, "https://docs.example.com/a")
    set_current_auth(_caller())
    request_work.begin()
    with context.request_memos_apart("links"):
        before = namespace_labels.items_memo.get()[1]
        before.items[(ORG, "view")] = {item: True}
    namespace_labels.renew_items_memo()
    renewed = namespace_labels.items_memo.get()[1]
    with context.request_memos_apart("links"):
        own = namespace_labels.items_memo.get()[1]
        assert own is not before and own is not renewed
        assert (own.items, own.apart) == ({}, renewed.apart)
    with context.request_memos_apart("links"):
        assert namespace_labels.items_memo.get()[1] is own


async def test_a_request_with_no_caller_reads_the_plain_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a worker or an auth-off request reads the removals: it has no reader
    to hide a row from."""
    loads = _removals(monkeypatch, LAPSED)
    set_current_auth(None)
    assert await namespace_labels.request_scope(ORG, ("t",)) == LabelScope(targets=("t",))
    assert loads == []


# The label sets of `t`'s shadow a caller reads: one that carries no items, one whose items
# admit the caller, and one read on the caller's own rows alone.
PLAIN_SET, ITEM_SET, OWN_SET, OTHER_SET = 21, 22, 23, 24
ANA = "human:ana"


def _shadow_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every name the loader reads label state under: the names the grant facts are read
    for, and the targets whose shadows' sets it reads (`_with_shadows`), which here lets
    in `PLAIN_SET`, `ITEM_SET` under `admitted` and `OWN_SET` on Ana's own rows for each
    target's shadow, as the real one does for a namespace and never for a reserved name."""
    names: list[str] = []

    async def primitives(org: str, asked: Any) -> Primitives:
        names.extend(asked)
        return Primitives(incarnations={"r": 5}, default_label={"t": ("q",)})

    async def with_shadows(org: str, scope: LabelScope) -> LabelScope:
        names.extend(scope.targets or ())
        shadows = [
            naming.shadow_of(t) for t in scope.targets or () if not naming.is_reserved_name(t)
        ]
        return dataclasses.replace(
            scope,
            org=org,
            shadows={s: (PLAIN_SET, ITEM_SET) for s in shadows},
            per_item={s: frozenset({ITEM_SET}) for s in shadows},
            own_only={s: frozenset({OWN_SET}) for s in shadows},
            own_actor=ANA,
        )

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "_with_shadows", with_shadows)
    return names


def _kept(scope: LabelScope, **row: Any) -> bool:
    """Whether a read of loom.memory under `scope` keeps `row` (`label_scope.admits`)."""
    return label_scope.admits({"reach_removed": [], **row}, scope, table="loom.memory")


async def test_a_callers_scope_over_a_derived_shadow_reads_the_rows_of_it_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's scope over a derived shadow's own name is its target's, narrowed to the
    shadow: it keeps the shadow's rows of the sets the caller reads (one carrying no items,
    one whose items admit the caller, under `admitted` alone, and one read on the caller's
    own rows alone), none of another set and none of the target itself, under the target's
    removals, and reads no label state under the shadow's name. Fails when the scope is
    built for the shadow's name, which holds no set and keeps every row of the shadow."""
    _removals(monkeypatch, LAPSED)
    _reach(monkeypatch, {})
    names = _shadow_reads(monkeypatch)
    shadow = naming.shadow_of("t")
    scope = await namespace_labels.request_scope(ORG, (shadow,))
    assert names and not any(naming.is_reserved_name(n) for n in names)
    assert (scope.targets, scope.unheld) == (("t",), {"t": (LAPSED.entry,)})
    keys: dict[str, Any] = {}
    label_scope.key_sql(scope, keys, table="loom.memory")
    assert keys["lk_n"] == [shadow]
    assert not _kept(scope, namespace="t")
    assert _kept(scope, namespace=shadow, label_set_id=PLAIN_SET)
    assert not _kept(scope, namespace=shadow, label_set_id=OTHER_SET)
    assert not _kept(scope, namespace=shadow, label_set_id=PLAIN_SET, reach_removed=[LAPSED.entry])
    assert _kept(scope, namespace=shadow, label_set_id=ITEM_SET)
    none = {"reach_removed": [], "namespace": shadow, "label_set_id": ITEM_SET}
    assert not label_scope.admits(none, scope, table="loom.memory", per_item=Rows.NONE)
    assert _kept(scope, namespace=shadow, label_set_id=OWN_SET, actor=ANA)
    assert not _kept(scope, namespace=shadow, label_set_id=OWN_SET, actor="human:ben")
    # The shadow's scope is built as the target's and kept in the request's memo for it.
    read = list(names)
    target = await namespace_labels.request_scope(ORG, ("t",))
    assert names == read
    assert label_scope.shadows_alone(target) == scope and _kept(target, namespace="t")


async def test_a_scope_over_a_shadow_and_another_namespace_reads_each_as_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's scope over `q` and `t`'s shadow reads `q` with its readable shadow and
    `t`'s shadow alone; one over a shadow and its target reads the target's whole scope;
    and one over a shadow's shadow, which no row is stored under, reads no row. No label
    state is read under a reserved name. Fails when a target's own rows are read where only
    its shadow was asked, a shadow's rows where only their target's sets admit them, or a
    shadow's name reaches the build as a target."""
    _removals(monkeypatch, LAPSED)
    _reach(monkeypatch, {})
    names = _shadow_reads(monkeypatch)
    shadow = naming.shadow_of("t")
    mixed = await namespace_labels.request_scope(ORG, ("q", shadow))
    assert (mixed.targets, mixed.shadows_only) == (("q", "t"), frozenset({"t"}))
    assert _kept(mixed, namespace="q") and not _kept(mixed, namespace="t")
    assert _kept(mixed, namespace=naming.shadow_of("q"), label_set_id=PLAIN_SET)
    assert _kept(mixed, namespace=shadow, label_set_id=PLAIN_SET)
    whole = await namespace_labels.request_scope(ORG, ("t", shadow))
    assert whole == await namespace_labels.request_scope(ORG, ("t",))
    deeper = await namespace_labels.request_scope(ORG, (naming.shadow_of(shadow),))
    assert deeper.targets == () and label_scope.namespaces_sql(deeper, {}) == "(0)"
    assert not _kept(deeper, namespace=shadow, label_set_id=PLAIN_SET)
    assert not _kept(deeper, namespace=naming.shadow_of(shadow), label_set_id=PLAIN_SET)
    assert names and not any(naming.is_reserved_name(n) for n in names)


async def test_a_request_with_no_caller_reads_a_shadow_target_plain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a worker or an auth-off request is refused a shadow target: it has no
    reader to hide a row from and reads the plain filter."""
    loads = _removals(monkeypatch, LAPSED)
    set_current_auth(None)
    shadow = naming.shadow_of("t")
    assert await namespace_labels.request_scope(ORG, (shadow,)) == LabelScope(targets=(shadow,))
    assert loads == []


async def test_boot_installs_the_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the installed loader is not `request_scope`, so a served read would
    take the plain filter."""
    _removals(monkeypatch, LAPSED)
    _reach(monkeypatch, {})
    namespace_labels.install(bot_of=run_reads.bot_family)
    assert label_scope.scoped() and label_scope.readiness_check().ok
    params: dict[str, Any] = {}
    sql = await label_scope.where(params, org=ORG, targets=["t"])
    assert "hasAny(reach_removed" in sql and params["ls_u0"] == [LAPSED.entry]
