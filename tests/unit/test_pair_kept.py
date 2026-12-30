"""A key's kept side (`server.memory.domain.labels.Pair`): a person's kept version is
served to that person alone, under a per-item mode other than `none`, and is never among
the versions a write or a delete removes in passing (`Pair.others`, `Pair.unserved`),
whoever writes and whatever its `user_id`. In a shadow whose label sets the loader read
short or not at all (a request with no caller loads none), the heads' unknown sets are
read by id before the pair is split (`labels.with_capped_kept`), a failed read refusing
the call, and inside a transaction they are judged by the heads' own entries
(`labels.held_kept`); an AST check holds every pair reader to one of the two."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts, _OrgState
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Rows
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import labels
from server.memory.domain import labels as rules
from server.memory.store.rows import Identity
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
T = "team"
SHADOW = naming.shadow_of(T)
X = "x@example.com"
SHARED_SET, KEPT_SET = 11, 22
KEPT_ENTRIES = ("r1#0", label_scope.kept_entry(X))
ROOT = Path(__file__).resolve().parents[2]


def _row(namespace: str, version: int, *, set_id: int = 0, entries: tuple[str, ...] = ()) -> Any:
    return SimpleNamespace(
        org=ORG,
        namespace=namespace,
        version=version,
        label_set_id=set_id,
        input_namespaces=list(entries),
        reach_removed=[],
        actor="",
        user_id=X,
        memory_key="k",
        source_uri="doc://a",
        tombstoned_at=None,
    )


@pytest.fixture
def shared() -> Any:
    """The version every reader of the target reads, stored under x's own user."""
    return _row(T, 5)


@pytest.fixture
def kept() -> Any:
    """x's newer kept version of the same key, in the target's shadow."""
    return _row(SHADOW, 9, set_id=KEPT_SET, entries=KEPT_ENTRIES)


def _scope(*readable: int) -> LabelScope:
    return LabelScope(
        targets=(T,),
        shadows={SHADOW: readable},
        per_item={SHADOW: frozenset(readable)},
        kept={SHADOW: frozenset({KEPT_SET})},
    )


def test_a_request_reading_no_per_item_rows_is_served_the_shared_version(
    shared: Any, kept: Any
) -> None:
    pair = rules.pair_of([shared, kept], _scope(KEPT_SET), person=X, per_item=Rows.NONE)
    assert pair.served is shared and pair.kept is None and pair.kept_side == (kept,)
    # An unattributed write landing under the target, or a delete of the shared version,
    # leaves the kept version live.
    assert pair.others(T) == () and pair.unserved() == ()


def test_the_person_is_served_the_newer_of_their_kept_version_and_the_shared_one(
    shared: Any, kept: Any
) -> None:
    pair = rules.pair_of([shared, kept], _scope(KEPT_SET), person=X)
    assert pair.served is kept and pair.serves_kept and pair.shared is shared
    # Their kept write or delete removes nothing else.
    assert pair.others(SHADOW, kept=True) == ()
    newer = _row(T, 12)
    assert rules.pair_of([newer, kept], _scope(KEPT_SET), person=X).served is newer


def test_another_reader_is_served_the_shared_version_and_never_removes_the_kept_one(
    shared: Any, kept: Any
) -> None:
    for scope, person in ((_scope(KEPT_SET), "y@example.com"), (_scope(), ""), (_scope(), X)):
        pair = rules.pair_of([shared, kept], scope, person=person)
        assert pair.served is shared and pair.kept_side == (kept,), person
        assert pair.others(T) == () and pair.unserved() == ()
    # A writer's own clause admits the kept version it wrote, which stays kept.
    mine = _row(SHADOW, 9, set_id=KEPT_SET, entries=KEPT_ENTRIES)
    mine.actor = "user:bot"
    pair = rules.pair_of([shared, mine], _scope(), own_actor="user:bot", table="loom.memory")
    assert pair.kept_version(mine) and pair.others(T) == ()


# --- a shadow the loader read short --------------------------------------------------------


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The shadow's two label sets as the loader reads them, the kept one second, with the
    request's reach and the label state faked; `cap` is `SETS_READ_MAX`."""
    rows = [
        {
            "namespace": SHADOW,
            "label_set_id": set_id,
            "input_namespaces": list(entries),
            "item_set_id": 0,
            "item_count": 0,
        }
        for set_id, entries in ((SHARED_SET, ("r1#0",)), (KEPT_SET, KEPT_ENTRIES))
    ]

    async def read_sets(org: str, shadows: list[str]) -> list[Any]:
        return [r for r in rows if r["namespace"] in shadows]

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return name in {T, "r1"}

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    monkeypatch.setattr(namespace_labels, "_read_sets", read_sets)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    namespace_labels._shadow_sets.clear()
    yield SimpleNamespace(rows=rows)
    namespace_labels._shadow_sets.clear()


class _SetsById:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[int, ...]]] = []
        self.fail = False

    async def __call__(self, org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        assert org == ORG, org
        self.calls.append((shadow, tuple(sorted(ids))))
        if self.fail:
            raise RuntimeError("replica down")
        return {KEPT_SET: KEPT_ENTRIES} if KEPT_SET in ids else {}


@pytest.fixture
def by_id(monkeypatch: pytest.MonkeyPatch) -> _SetsById:
    fake = _SetsById()
    monkeypatch.setattr(namespace_labels, "sets_by_id", fake)
    return fake


async def _loaded_scope(monkeypatch: pytest.MonkeyPatch, cap: int) -> LabelScope:
    """The request's scope of the target as the loader builds it under `cap`, installed as
    the scope every pair reader reads."""
    monkeypatch.setattr(namespace_labels, "SETS_READ_MAX", cap)
    scope = await namespace_labels._with_shadows(ORG, LabelScope(targets=(T,)))

    async def current(org: str, targets: Any) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "scope", current)
    return scope


async def _pairs(monkeypatch: pytest.MonkeyPatch, shared: Any, kept: Any) -> list[Any]:
    """The pair of the shared version and x's kept one as `key_pair`, `record_pair` and
    `document_pair` read it."""
    import server.memory.store as memory_repo
    from server.memory.store import records as records_store

    async def live_heads_of_key(*a: Any, **kw: Any) -> list[Any]:
        return [shared, kept]

    async def active_records_of_key(*a: Any, **kw: Any) -> list[Any]:
        return [shared, kept]

    monkeypatch.setattr(memory_repo, "live_heads_of_key", live_heads_of_key)
    monkeypatch.setattr(records_store, "active_records_of_key", active_records_of_key)
    identity = Identity(org=ORG, namespace=T, agent="a", user_id=X)
    return [
        await labels.key_pair(identity, "k", scope=WHOLE_NAMESPACE),
        await labels.record_pair(ORG, T, "decision", "k"),
        await labels.document_pair(ORG, T, [shared, kept]),
    ]


async def test_a_capped_shadow_reads_the_heads_unknown_sets_by_id_once(
    loaded: Any, by_id: _SetsById, shared: Any, kept: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = await _loaded_scope(monkeypatch, cap=1)
    assert scope.capped == frozenset({SHADOW}) and scope.kept == {}
    for pair in await _pairs(monkeypatch, shared, kept):
        assert pair.kept_side == (kept,)
        assert pair.others(T) == () and pair.unserved() == ()
    assert by_id.calls == [(SHADOW, (KEPT_SET,))] * 3


async def test_a_capped_shadow_whose_sets_cannot_be_read_by_id_refuses_the_call(
    loaded: Any, by_id: _SetsById, shared: Any, kept: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A head the write cannot prove kept or not is neither removed in passing nor taken
    for a kept one, which would hide a shared version from its person and refuse their
    write 422: the call answers a retryable 503 and writes nothing."""
    from server.auth.namespace_labels import LabelStateUnavailable

    await _loaded_scope(monkeypatch, cap=1)
    by_id.fail = True
    with pytest.raises(LabelStateUnavailable) as raised:
        await _pairs(monkeypatch, shared, kept)
    assert raised.value.extra["reason"] == "label_state_unavailable"
    assert raised.value.extra["retry_after_s"] == 5
    assert str(raised.value) == labels.KEPT_SETS_UNREAD_TEXT


async def test_unread_label_state_reads_the_heads_sets_by_id_in_the_callers_org(
    loaded: Any, by_id: _SetsById, shared: Any, kept: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A loader that cannot read the shadow's sets marks the scope unread, naming no org:
    each pair reader reads the heads' sets by id in the org its caller names (`_SetsById`
    holds it to `ORG`), so a kept head is never retired as the shared version, and a
    failed read refuses the call."""
    from server.auth.namespace_labels import LabelStateUnavailable

    async def read_sets(org: str, shadows: list[str]) -> list[Any]:
        raise RuntimeError("replica down")

    monkeypatch.setattr(namespace_labels, "_read_sets", read_sets)
    scope = await _loaded_scope(monkeypatch, cap=50)
    assert scope.shadows_unread and scope.org == "" and scope.kept == {}
    for pair in await _pairs(monkeypatch, shared, kept):
        assert pair.kept_side == (kept,) and pair.others(T) == ()
    assert by_id.calls == [(SHADOW, (KEPT_SET,))] * 3
    by_id.fail = True
    with pytest.raises(LabelStateUnavailable):
        await _pairs(monkeypatch, shared, kept)


async def test_a_read_by_id_that_names_no_org_refuses_rather_than_read_a_rows_org(
    by_id: _SetsById, shared: Any, kept: Any
) -> None:
    """A working-memory head carries no org, and nor does a scope whose sets went unread:
    a call that names none refuses (503) and reads nothing, rather than read the sets in
    no org and find no kept one."""
    from server.auth.namespace_labels import LabelStateUnavailable

    scope = LabelScope(targets=(T,), shadows_unread=True)
    with pytest.raises(LabelStateUnavailable):
        await labels.with_capped_kept("", scope, [shared, kept])
    assert by_id.calls == []


async def test_a_request_with_no_caller_reads_the_heads_sets_by_id(
    by_id: _SetsById, shared: Any, kept: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request with no caller (a worker, auth off) loads no label set, so its scope
    knows no kept one: each pair reader reads the heads' sets by id, so a write it makes
    over the key, such as a worker's memory.set, leaves the kept version live."""
    from server.auth import context
    from server.memory.app import write

    assert context.current_auth() is None
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    assert (await label_scope.scope(ORG, [T])).loaded == {}
    pairs = await _pairs(monkeypatch, shared, kept)
    for pair in pairs:
        assert pair.kept_side == (kept,) and pair.others(T) == () and pair.unserved() == ()
    assert by_id.calls == [(SHADOW, (KEPT_SET,))] * 3
    removed: list[tuple[Any, ...]] = []

    async def supersede_other_name(rows: Any, op: str) -> None:
        removed.append(tuple(rows))

    monkeypatch.setattr(labels, "supersede_other_name", supersede_other_name)
    stored = SimpleNamespace(pair=pairs[0], memory_row={"namespace": T}, label=None)
    stored.input = SimpleNamespace(proposed=False)
    await write._supersede_other_name(stored)  # type: ignore[arg-type]
    assert removed == [()]


def test_a_shadows_loaded_sets_name_their_kept_ones_once() -> None:
    """`ShadowSets.ids` and `ShadowSets.kept`, found as the sets are loaded, are what each
    request's scope reads (`LabelScope.loaded`, `LabelScope.kept`)."""
    from server.auth.namespace_labels import ShadowSet, ShadowSets

    held = ShadowSets((ShadowSet(SHARED_SET, ("r1#0",)), ShadowSet(KEPT_SET, KEPT_ENTRIES)))
    assert held.kept == frozenset({KEPT_SET}) and ShadowSets().kept == frozenset()
    assert held.ids == frozenset({SHARED_SET, KEPT_SET}) and ShadowSets().ids == frozenset()
    assert held == ShadowSets(held.sets)


async def test_many_keys_unknown_sets_take_one_read(
    loaded: Any, by_id: _SetsById, shared: Any, kept: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that takes the served version of many keys or addresses (`labels.served_by`:
    memory.import's key heads, the documents a source claims) reads a capped shadow's
    unknown sets once for all of them."""
    scope = await _loaded_scope(monkeypatch, cap=1)
    other = _row(SHADOW, 7, set_id=44, entries=("r2#0",))
    served = await labels.served_by(ORG, {"k": [shared, kept], "j": [shared, other]}, scope)
    assert served == {"k": shared, "j": shared}
    assert by_id.calls == [(SHADOW, (KEPT_SET, 44))]


async def test_a_shadow_loaded_whole_takes_no_statement(
    loaded: Any, by_id: _SetsById, shared: Any, kept: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = await _loaded_scope(monkeypatch, cap=50)
    assert scope.capped == frozenset() and scope.kept == {SHADOW: frozenset({KEPT_SET})}
    for pair in await _pairs(monkeypatch, shared, kept):
        assert pair.kept_side == (kept,) and pair.others(T) == ()
    assert by_id.calls == []


@pytest.mark.parametrize("cached", [(SHARED_SET,), ()])
async def test_a_kept_set_stored_since_the_shadow_was_loaded_is_read_by_id(
    loaded: Any,
    by_id: _SetsById,
    shared: Any,
    kept: Any,
    monkeypatch: pytest.MonkeyPatch,
    cached: tuple[int, ...],
) -> None:
    """A shadow loaded whole before x's kept set was stored (on another replica, its copy
    stays until the label set watermark moves) lacks that set: the kept head's set is read
    by id, so the head stays on the kept side, also when the copy held no set at all."""
    loaded.rows[:] = [r for r in loaded.rows if r["label_set_id"] in cached]
    scope = await _loaded_scope(monkeypatch, cap=50)
    assert scope.capped == frozenset() and scope.loaded == {SHADOW: frozenset(cached)}
    for pair in await _pairs(monkeypatch, shared, kept):
        assert pair.kept_side == (kept,) and pair.others(T) == ()
    assert by_id.calls == [(SHADOW, (KEPT_SET,))] * 3


async def test_an_unknown_set_that_holds_no_kept_entry_stays_on_the_shared_side(
    loaded: Any, by_id: _SetsById, shared: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A labelled version under the shadow whose set the loader did not reach is read by
    id and, holding no kept entry, goes with an unlabelled write under the target."""
    await _loaded_scope(monkeypatch, cap=1)
    labelled = _row(SHADOW, 9, set_id=33, entries=("r2#0",))
    pair = await labels.document_pair(ORG, T, [shared, labelled])
    assert pair.kept_side == () and pair.others(T) == (labelled,)
    assert by_id.calls == [(SHADOW, (33,))]


class _Counting(RecordingCH):
    """A client that notes each statement in the request's work, as the real one notes
    its summary, and answers it with no rows."""

    def _read(self, kind: str, sql: str, params: Any, *rest: Any, **kw: Any) -> Any:
        rows = super()._read(kind, sql, params, *rest, **kw)
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 1, "elapsed_ns": 1000})
        return rows


async def test_a_memory_key_pairs_read_of_an_unknown_set_counts_no_statement(
    loaded: Any, shared: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read by id of a set the loaded copy lacks counts in the request's
    work: a memory write over a key whose other version is another label's, in a capped
    shadow, would count a statement that one over a key with no such version does not.
    The read is sent, as private work."""
    import server.memory.store as memory_repo

    await _loaded_scope(monkeypatch, cap=1)
    client = _Counting(strict=False).install(monkeypatch)
    theirs = _row(SHADOW, 9, set_id=33, entries=("r2#0",))
    identity = Identity(org=ORG, namespace=T, agent="a", user_id=X)

    async def counted(rows: list[Any]) -> int:
        async def live_heads_of_key(*a: Any, **kw: Any) -> list[Any]:
            return rows

        monkeypatch.setattr(memory_repo, "live_heads_of_key", live_heads_of_key)
        work = request_work.RequestWork()
        with request_work.http_owner({}), request_work.bind(work):
            pair = await labels.key_pair(identity, "k", scope=WHOLE_NAMESPACE)
        assert pair.served is shared
        return work.ch_statements

    assert await counted([shared, theirs]) == await counted([shared])
    assert ["label_sets" in c.sql for c in client.calls] == [True]


def test_inside_a_transaction_an_unknown_set_is_judged_by_its_heads_entries(
    kept: Any, shared: Any
) -> None:
    """No statement runs while a block's row is locked: a set the loader did not reach is
    kept exactly when the head that carries it holds a kept entry, so a labelled shared
    block still goes with a write of the shared one and a kept block never does."""
    scope = LabelScope(targets=(T,), capped=frozenset({SHADOW}))
    pair = labels.held_block_pair([shared, kept], scope)
    assert pair.kept_side == (kept,) and pair.others(T) == ()
    labelled = _row(SHADOW, 9, set_id=33, entries=("r2#0",))
    pair = labels.held_block_pair([shared, labelled], scope)
    assert pair.kept_side == () and pair.others(T) == (labelled,)
    assert labels.held_kept(scope, [shared, labelled]) is scope


# --- every pair reader knows the kept sets -----------------------------------------------

# The helpers that make a scope's kept sets whole before a pair is split: by a read of the
# unknown sets, or, inside a transaction where no statement runs, by the heads' entries.
_KEPT_WHOLE = {"with_capped_kept", "held_kept"}
# The modules that may call the domain's `pair_of`: the domain itself and the pair readers.
_PAIR_READERS = {"server/memory/domain/labels.py", "server/memory/app/labels.py"}


def _domain_aliases(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The names a module binds to `server.memory.domain.labels`, and those it binds to
    that module's `pair_of`."""
    modules: set[str] = set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "server.memory.domain":
            modules |= {a.asname or a.name for a in node.names if a.name == "labels"}
        elif isinstance(node, ast.ImportFrom) and node.module == "server.memory.domain.labels":
            names |= {a.asname or a.name for a in node.names if a.name == "pair_of"}
        elif isinstance(node, ast.Import):
            modules |= {
                a.asname for a in node.names if a.name == "server.memory.domain.labels" and a.asname
            }
    return modules, names


def _calls(node: ast.AST, modules: set[str], names: set[str]) -> set[str]:
    """The names `node` calls: `pair_of` for a call of the domain's, else the bare or
    attribute name."""
    out: set[str] = set()
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        f = call.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.attr == "pair_of" and f.value.id not in modules:
                continue
            out.add(f.attr)
        elif isinstance(f, ast.Name) and (f.id != "pair_of" or f.id in names):
            out.add(f.id)
    return out


def test_every_pair_reader_makes_the_kept_sets_whole_before_it_splits() -> None:
    callers: dict[str, list[str]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(), rel)
        modules, names = _domain_aliases(tree)
        if not modules and not names:
            continue
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            called = _calls(fn, modules, names)
            if "pair_of" in called and rel != "server/memory/domain/labels.py":
                callers.setdefault(rel, []).append(fn.name)
                assert called & _KEPT_WHOLE, f"{rel}:{fn.name} splits a pair unknown sets aside"
    assert set(callers) <= _PAIR_READERS, callers
    assert {"_split_all", "held_block_pair"} <= set(callers["server/memory/app/labels.py"])


def test_a_pair_reader_that_skips_the_kept_sets_fails_the_check() -> None:
    tree = ast.parse(
        "from server.memory.domain import labels as rules\n"
        "async def reader(rows, scope):\n"
        "    return rules.pair_of(rows, scope)\n"
    )
    modules, names = _domain_aliases(tree)
    fn = tree.body[1]
    assert "pair_of" in _calls(fn, modules, names)
    assert not _calls(fn, modules, names) & _KEPT_WHOLE
    # Another module's `pair_of` is no pair reader.
    other = ast.parse("from x import pair_of\ndef f(a, b):\n    return pair_of(a, b)\n")
    assert "pair_of" not in _calls(other.body[1], *_domain_aliases(other))


# --- a keyed write beside the kept side ----------------------------------------------------


def _label(*entries: str, outcome: str = "kept") -> Any:
    from server.memory.domain.labels import LabelSet, Resolved

    resolved = Resolved(outcome, (), X, "derived_from_mirror")  # type: ignore[arg-type]
    return LabelSet(entries, (), "person", "person", resolved=resolved)


def test_a_write_whose_row_would_rewrite_a_version_it_does_not_revise_is_refused(
    shared: Any, kept: Any
) -> None:
    import dataclasses

    from server.core.errors import ValidationError

    pair = rules.pair_of([shared, kept], _scope(KEPT_SET), person=X)
    kept_label, shared_label = _label(*KEPT_ENTRIES), _label("r1#0", outcome="labelled")
    # The person's own kept version takes their kept revision and their labelled one; a
    # shared row lands on the shared version.
    labels.refuse_over_other_side(pair, kept, kept_label)
    labels.refuse_over_other_side(pair, kept, shared_label)
    labels.refuse_over_other_side(pair, shared, shared_label)
    labels.refuse_over_other_side(pair, None, kept_label)
    compared = dataclasses.replace(pair, served=shared)
    labels.refuse_over_other_side(compared, kept, kept_label)
    refused = [
        (pair, shared, kept_label),
        # Compared against the shared version, a row that is not kept never replaces the
        # kept one.
        (compared, kept, shared_label),
    ]
    for p, head, label in refused:
        with pytest.raises(ValidationError) as raised:
            labels.refuse_over_other_side(p, head, label)
        assert raised.value.extra == {"reason": "kept_beside_shared"}
    # Another person's kept version, and one a request reading no per-item rows is not
    # served, are never the version a write lands on, and the refusal names nothing of it.
    hidden = [
        rules.pair_of([shared, kept], _scope(KEPT_SET), person="y@example.com"),
        rules.pair_of([shared, kept], _scope(KEPT_SET), person=X, per_item=Rows.NONE),
    ]
    for p in hidden:
        for document in (False, True):
            with pytest.raises(ValidationError) as raised:
                labels.refuse_over_other_side(p, kept, None, document=document)
            assert raised.value.extra == {"reason": "row_key_held"}
            assert "kept" not in str(raised.value) and "person" not in str(raised.value)


def test_a_compare_and_set_naming_the_shared_hash_revises_the_shared_version(
    shared: Any, kept: Any
) -> None:
    from server.core.hashing import served_content_sha256
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write

    shared.value, kept.value = "the team's plan", "my plan"
    body = MemorySetInput(org=ORG, namespace=T, agent="a", memory_key="k", value="v")
    team, mine = served_content_sha256("the team's plan"), served_content_sha256("my plan")
    pair = rules.pair_of([shared, kept], _scope(KEPT_SET), person=X)
    for sha, served in ((team, shared), (mine, kept), ("absent", kept), ("", kept)):
        body.if_match_sha256 = sha
        assert write._compared(body, pair).served is served, sha
    # The shared version newer than the kept one: the hash of either still names it.
    newer = _row(T, 12)
    newer.value = "the team's plan"
    pair = rules.pair_of([newer, kept], _scope(KEPT_SET), person=X)
    for sha, served in ((team, newer), (mine, kept), ("absent", newer)):
        body.if_match_sha256 = sha
        assert write._compared(body, pair).served is served, sha
    # A reader served one version alone compares against that one.
    other = rules.pair_of([shared, kept], _scope(KEPT_SET), person="y@example.com")
    body.if_match_sha256 = mine
    assert write._compared(body, other).served is shared


def test_a_kept_rows_answer_names_the_shared_version_it_left(shared: Any) -> None:
    shared.memory_id = "m-shared"
    label = labels.with_shared_unchanged(_label(*KEPT_ENTRIES), shared)
    assert label is not None and label.resolved is not None
    assert label.resolved.shared_unchanged == ("m-shared", "k")
    fields = labels.per_item_fields(label)
    assert fields["withheld"].shared_unchanged.model_dump() == {"memory_id": "m-shared", "key": "k"}
    labelled = _label("r1#0", outcome="labelled")
    assert labels.with_shared_unchanged(labelled, shared) is labelled
    assert (
        labels.with_shared_unchanged(_label(*KEPT_ENTRIES), None).resolved.shared_unchanged is None
    )
