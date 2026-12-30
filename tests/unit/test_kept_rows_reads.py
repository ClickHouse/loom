"""An automatic read that serves the caller's own per-item rows, at `"own"` or `true`, reads
back the rows a write kept for the caller's person (`per_item_scope.OwnKept`), filed under
the person's user whatever user the read names: `memory.get`, `memory.bulk_get` and
`memory.list` take them beside the user they name, one row of a key, that user's own first,
and a `memory.delete` deletes the caller's own kept row of the key with the named user's
row, or alone. A delete made in process reaches no kept row.

A defect these fail on: a read that drops the kept term, at `"own"` too, or takes it at
`false`, takes another writer's row, a row kept for another person or a labelled row of
another user, ranks a kept row above the named user's own, answers a key twice, or puts the
term (which reads columns outside the sort key) before the merge; a read without kept rows,
or of no label set of the shadow, whose statement changed; a get that serves the kept row
before the named user's row under another agent; a lookup of the kept row alone that the
named user's row hides; a delete that reaches a row that is not the caller's own kept row,
leaves the kept row of a key it deleted, takes the person's shared version of the key with
the kept row, or what follows the key while that version lives, tombstones a row before
every refusal, or, where the named user holds no row the caller is served, leaves that
user's versions the caller is not served, removes them after the kept row or when a refusal
answers, or judges a summary the caller is not served twice, or not at all when the kept
row's removal fails; an in-process delete, such as the forget step's under every agent and
session, that reaches a kept row; a score list that hands its page's rows on under the
target's name, or marks its answer for a row the authority no longer serves.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, per_item_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.per_item_scope import Items, OwnKept, Rows
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.app import after_write, handlers, run_reads
from server.memory.store import lifecycle, pg_memory
from server.memory.store.rows import identity_key
from server.memory.store.sql import own_kept_read, user_sql
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.memory_store import MemoryStore, wire_memory_store

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
SET = 7  # the label set every shadow row of these carries, which the reader may read
ANA = OwnKept("ana", "human:ana")
IDENTITY = memory_repo.Identity(org=ORG, namespace=NS, agent="a", user_id="-", session_id="-")
# The kept entries the readable sets of the shadow hold.
KEPT = {SHADOW: frozenset({"user:ana#kept"})}


@pytest.fixture
def shadow_read(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A loader whose scope of NS reads its shadow's rows of the set `SET`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (SET,)}, kept_person_entries=KEPT)

    monkeypatch.setattr(label_scope, "_loader", load)
    yield


@pytest.fixture
def unbound_scope() -> Iterator[None]:
    """No per-item scope bound, before and after."""
    per_item_scope.clear()
    yield
    per_item_scope.clear()


def _row(
    key: str,
    *,
    namespace: str = NS,
    user: str = "-",
    actor: str = "human:ana",
    entries: tuple[str, ...] = (),
    version: int = 1,
    tombstoned: bool = False,
) -> str:
    shadowed = namespace != NS
    memory_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{user}/{key}")
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, status, actor, input_namespaces,"
        f" label_set_id, tombstoned_at) VALUES ('{ORG}', '{namespace}', 'a', '{user}', '-',"
        f" '{key}', '{memory_id}', 'semantic', '\"{key}\"', {version}, 'active', '{actor}',"
        f" {list(entries)!r}, {SET if shadowed else 0}, {'now()' if tombstoned else 'NULL'})"
    )


# Ana's own row of the target under no user; her kept row, filed under her handle as the
# directory spells it; another writer's row kept for her; her row kept for another person;
# her labelled row of another user; and a key held under no user and kept for her, the
# kept version the newer.
ROWS = (
    _row("plain"),
    _row("kept", namespace=SHADOW, user="Ana", entries=("user:ana#kept",)),
    _row("other-writer", namespace=SHADOW, user="bo", actor="human:bo", entries=("user:ana#kept",)),
    _row("other-person", namespace=SHADOW, user="bo", entries=("user:bo#kept",)),
    _row("labelled", namespace=SHADOW, user="carol", entries=("r#0:default_label",)),
    _row("both"),
    _row("both", namespace=SHADOW, user="ana", entries=("user:ana#kept",), version=2),
)


def test_the_user_term_is_the_plain_one_without_kept_rows() -> None:
    params: dict[str, Any] = {}
    assert user_sql("alice", NS, None, params) == "user_id = {uid:String}"
    assert params == {"uid": "alice"}


def test_the_kept_term_names_the_shadow_the_entry_and_the_writer() -> None:
    params: dict[str, Any] = {}
    term = user_sql("-", f"{NS}", OwnKept("ana", "human:Ana"), params)
    assert term == (
        "(user_id = {uid:String} OR (namespace = {kept_shadow:String}"
        " AND has(input_namespaces, {kept_entry:String}) AND actor = {kept_actor:String}))"
    )
    assert params == {
        "uid": "-",
        "kept_shadow": SHADOW,
        "kept_entry": "user:ana#kept",
        "kept_actor": "human:Ana",
    }
    # A read of the shadow itself names the same shadow.
    params = {}
    user_sql("-", SHADOW, ANA, params)
    assert params["kept_shadow"] == SHADOW


def test_the_postgres_term_binds_its_values_after_the_statements() -> None:
    args: list[Any] = ["acme", "k"]
    assert pg_memory._user_sql("alice", NS, None, args) == ("user_id = $3", "")
    assert args == ["acme", "k", "alice"]
    args = ["acme", "k"]
    term, first = pg_memory._user_sql("-", NS, ANA, args)
    assert term == (
        "(user_id = $3 OR (namespace = $4 AND (row->'input_namespaces') ? $5"
        " AND row->>'actor' = $6))"
    )
    # The user's head answers first, by the argument the term bound: the user once.
    assert first == "(user_id = $3) DESC, "
    assert args == ["acme", "k", "-", SHADOW, "user:ana#kept", "human:ana"]
    args = ["acme", "k"]
    assert pg_memory._own_kept_sql(NS, ANA, args) == (
        "(namespace = $3 AND (row->'input_namespaces') ? $4 AND row->>'actor' = $5)"
    )
    assert args == ["acme", "k", SHADOW, "user:ana#kept", "human:ana"]


@pytest.mark.asyncio
async def test_the_postgres_lookup_of_the_kept_row_alone_names_no_user(
    monkeypatch: pytest.MonkeyPatch, shadow_read: None
) -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(sql: str, *args: Any) -> None:
        sent.append((sql, args))

    monkeypatch.setattr(pg_memory.pg, "fetchrow", fetchrow)
    key = (ORG, NS, "a", "-", "-", "k")
    await pg_memory.head_by_key(key, scope=WHOLE_NAMESPACE, own_kept=ANA, own_kept_only=True)
    sql, args = sent[0]
    assert (
        "agent = $3 AND (namespace = $4 AND (row->'input_namespaces') ? $5"
        " AND row->>'actor' = $6) AND session_id = $7"
    ) in sql
    where = sql.split("FROM loom.memory_current WHERE ", 1)[1].partition(" ORDER BY")[0]
    assert "user_id" not in where
    assert args[:7] == (ORG, "k", "a", SHADOW, "user:ana#kept", "human:ana", "-")
    # A read without kept rows sends the statement it sent.
    sent.clear()
    await pg_memory.head_by_key(key, scope=WHOLE_NAMESPACE)
    assert "AND agent = $3 AND user_id = $4 AND session_id = $5 AND" in sent[0][0]
    # Where no set the request reads holds the kept entry, the lookup sends nothing.
    sent.clear()
    unheld = LabelScope(targets=(NS,), shadows={SHADOW: (SET,)})
    monkeypatch.setattr(label_scope, "_loader", lambda org, targets: _ready(unheld))
    assert (
        await pg_memory.head_by_key(key, scope=WHOLE_NAMESPACE, own_kept=ANA, own_kept_only=True)
        is None
    )
    assert sent == []


async def _ready(scope: LabelScope) -> LabelScope:
    return scope


@pytest.mark.asyncio
async def test_a_read_without_kept_rows_sends_the_statement_it_sent(shadow_read: None) -> None:
    ch = RecordingCH(strict=False)
    await memory_repo.get_by_key(IDENTITY, "k", scope=WHOLE_NAMESPACE, ch=ch)
    await memory_repo.list_by_namespace(IDENTITY, scope=WHOLE_NAMESPACE, ch=ch)
    for call in ch.calls:
        assert "kept_" not in call.sql and "{uid:String} DESC" not in call.sql, call.sql
    get_sql = ch.calls[0].sql
    assert (
        "AND agent = {agent:String} AND user_id = {uid:String} AND session_id = {sid:String}"
        in get_sql
    )


@pytest.mark.parametrize(
    "scope",
    [
        LabelScope(targets=(NS,)),  # no readable set of the shadow
        LabelScope(targets=(NS,), shadows={SHADOW: (SET,)}),  # none holds a kept entry
        LabelScope(
            targets=(NS,),
            shadows={SHADOW: (SET,)},
            kept_person_entries={SHADOW: frozenset({"user:bo#kept"})},
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_read_of_no_set_holding_the_persons_kept_entry_takes_no_kept_rows(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope
) -> None:
    """The kept term reads the agent's rows of the shadow: a read where no readable set
    holds the person's kept entry, which serves no kept row, does not pay for it."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordingCH(strict=False)
    await memory_repo.get_by_key(IDENTITY, "k", scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA)
    await memory_repo.list_by_namespace(IDENTITY, scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA)
    await memory_repo.count_by_namespace(IDENTITY, scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA)
    await memory_repo.get_many_by_keys(IDENTITY, ["k"], scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA)
    sent = len(ch.calls)
    assert sent
    # The lookup of the kept row alone has nothing to read.
    alone = await memory_repo.get_by_key(
        IDENTITY, "k", scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA, own_kept_only=True
    )
    assert alone is None and len(ch.calls) == sent
    for call in ch.calls:
        assert "kept_" not in call.sql and "LIMIT 1 BY agent" not in call.sql, call.sql
        assert "uniqExact" not in call.sql, call.sql


def test_a_capped_shadow_takes_the_kept_rows() -> None:
    """The loader could not read the capped shadow's sets whole: one may hold the entry."""
    capped = LabelScope(targets=(NS,), shadows={SHADOW: (SET,)}, capped=frozenset({SHADOW}))
    assert own_kept_read(ANA, capped, NS) == ANA
    held = LabelScope(targets=(NS,), shadows={SHADOW: (SET,)}, kept_person_entries=KEPT)
    assert own_kept_read(ANA, held, NS) == ANA
    assert own_kept_read(None, capped, NS) is None


# Ana's kept set read on her own rows alone: a collection limit of the read's clamp refuses
# her its items, though their lists admit her (`LabelScope.own_only`).
CLAMPED = LabelScope(
    targets=(NS,),
    own_only={SHADOW: frozenset({SET})},
    own_actor="human:ana",
    kept_person_entries=KEPT,
)


def test_a_kept_set_read_on_the_readers_own_rows_alone_takes_the_kept_rows() -> None:
    """Memory reads serve such a set's rows to their writer, so the kept term, which binds
    that writer too, reads the caller's kept rows of it."""
    assert own_kept_read(ANA, CLAMPED, NS) == ANA
    # Without the writer the set is not read, and neither are its kept rows.
    assert own_kept_read(ANA, LabelScope(targets=(NS,), own_only=CLAMPED.own_only), NS) is None


@pytest.mark.asyncio
async def test_the_kept_term_is_applied_after_the_merge(shadow_read: None) -> None:
    ch = RecordingCH(strict=False)
    await memory_repo.get_by_key(IDENTITY, "k", scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA)
    sql = ch.calls[0].sql
    head, _, where = sql.partition("\n        WHERE ")
    assert "PREWHERE" in head and "kept_" not in head
    assert "has(input_namespaces, {kept_entry:String})" in where
    assert "ORDER BY user_id = {uid:String} DESC, " in where
    # Read alone, the kept row is looked up under no user, in no user's order.
    await memory_repo.get_by_key(
        IDENTITY, "k", scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA, own_kept_only=True
    )
    head, _, where = ch.calls[1].sql.partition("\n        WHERE ")
    prewhere = head.partition("PREWHERE")[2]
    assert "user_id" not in prewhere and "kept_" not in prewhere
    assert "AND (namespace = {kept_shadow:String} AND has(" in where
    assert "{uid:String}" not in where


_LOCAL = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


@_LOCAL
@pytest.mark.asyncio
async def test_a_list_and_its_count_take_the_callers_own_kept_rows(shadow_read: None) -> None:
    ch = LocalCH(ddl("memory"), *ROWS)

    async def listed(own_kept: OwnKept | None) -> tuple[list[tuple[str, str]], int]:
        rows = await memory_repo.list_by_namespace(
            IDENTITY, scope=WHOLE_NAMESPACE, ch=ch, order_by="memory_key_asc", own_kept=own_kept
        )
        count = await memory_repo.count_by_namespace(
            IDENTITY, scope=WHOLE_NAMESPACE, ch=ch, own_kept=own_kept
        )
        return sorted((r.memory_key, r.user_id) for r in rows), count

    assert await listed(None) == ([("both", "-"), ("plain", "-")], 2)
    # A key held both under the named user and as a kept row is listed once, the user's.
    assert await listed(ANA) == ([("both", "-"), ("kept", "Ana"), ("plain", "-")], 3)
    # Its preview page and its newest-first order take the same rows.
    page = await memory_repo.list_by_namespace(
        IDENTITY, scope=WHOLE_NAMESPACE, ch=ch, preview=True, own_kept=ANA
    )
    assert sorted((r.memory_key, r.user_id) for r in page) == [
        ("both", "-"),
        ("kept", "Ana"),
        ("plain", "-"),
    ]
    # Another writer reads none of the rows kept for Ana, nor does Ana's writer as another
    # person.
    assert (await listed(OwnKept("ana", "human:carl")))[1] == 2
    assert (await listed(OwnKept("carl", "human:ana")))[1] == 2


@_LOCAL
@pytest.mark.asyncio
async def test_a_get_takes_the_kept_row_after_the_named_users_own(shadow_read: None) -> None:
    ch = LocalCH(ddl("memory"), *ROWS)

    async def got(key: str, own_kept: OwnKept | None = ANA) -> tuple[str, str] | None:
        row = await memory_repo.get_by_key(
            IDENTITY, key, scope=WHOLE_NAMESPACE, ch=ch, own_kept=own_kept
        )
        return None if row is None else (row.namespace, row.user_id)

    assert await got("kept", None) is None
    assert await got("kept") == (SHADOW, "Ana")
    for key in ("other-writer", "other-person", "labelled"):
        assert await got(key) is None, key
    # The named user's own row answers its key before the newer kept one.
    assert await got("both") == (NS, "-")
    wide = IDENTITY.model_copy(update={"agent": "*", "user_id": "alice", "session_id": "*"})
    row = await memory_repo.get_by_key(wide, "kept", scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA)
    assert row is not None and row.user_id == "Ana"

    async def alone(key: str, identity: Any = IDENTITY) -> tuple[str, str] | None:
        row = await memory_repo.get_by_key(
            identity, key, scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA, own_kept_only=True
        )
        return None if row is None else (row.namespace, row.user_id)

    # Looked up alone, the kept row of a key the named user holds too is found, and no other.
    assert await alone("both") == (SHADOW, "ana")
    for key in ("plain", "other-writer", "other-person", "labelled"):
        assert await alone(key) is None, key
    assert await alone("kept", IDENTITY.model_copy(update={"agent": "*"})) == (SHADOW, "Ana")


@_LOCAL
@pytest.mark.asyncio
async def test_a_kept_row_of_a_set_read_on_the_readers_own_rows_alone_is_read_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store's automatic read at `true` under no user, where a collection limit refuses
    the reader its kept set's items, still reads the reader's kept row back: the get, the
    list and the bulk read, and no other writer's row of that set."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return CLAMPED

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = LocalCH(ddl("memory"), *ROWS)
    row = await memory_repo.get_by_key(IDENTITY, "kept", scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA)
    assert row is not None and (row.namespace, row.user_id) == (SHADOW, "Ana")
    for key in ("other-writer", "other-person", "labelled"):
        assert (
            await memory_repo.get_by_key(IDENTITY, key, scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA)
            is None
        ), key
    rows = await memory_repo.list_by_namespace(
        IDENTITY, scope=WHOLE_NAMESPACE, ch=ch, order_by="memory_key_asc", own_kept=ANA
    )
    assert sorted((r.memory_key, r.user_id) for r in rows) == [
        ("both", "-"),
        ("kept", "Ana"),
        ("plain", "-"),
    ]
    keys = ["kept", "other-writer", "other-person", "labelled"]
    bulk = await memory_repo.get_many_by_keys(
        IDENTITY, keys, scope=WHOLE_NAMESPACE, ch=ch, own_kept=ANA
    )
    assert [(r.memory_key, r.user_id) for r in bulk] == [("kept", "Ana")]


# The scope Ana's check builds for a read that serves her own per-item rows and no per-item
# document (`include_per_item: "own"`): every set it admits is read on her own rows alone.
OWN_ROWS = LabelScope(
    targets=(NS,),
    own_only={SHADOW: frozenset({SET})},
    own_actor=ANA.actor,
    kept_person_entries=KEPT,
)


@_LOCAL
@pytest.mark.asyncio
@pytest.mark.parametrize(("sent", "read_back"), [("own", True), (False, False)])
async def test_an_automatic_read_at_own_reads_the_kept_row_back_and_one_at_false_none(
    monkeypatch: pytest.MonkeyPatch,
    unbound_scope: None,
    sent: per_item_scope.Sent,
    read_back: bool,
) -> None:
    """Fails when a store's automatic read at `"own"` under no user leaves out the row a
    write kept for the reader's person, which its check reads on the reader's own rows
    alone, or takes another writer's row of that set; or when one at `false`, which serves
    no per-item row and whose check reads no set that carries items, takes the kept row."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return OWN_ROWS if sent == "own" else LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    facts = per_item_scope.RequestFacts(
        op="memory.list", transport="http", automatic=True, own_actor=ANA.actor, own_kept=ANA
    )
    per_item_scope.bind(per_item_scope.resolve(per_item_scope.CensusClass.BULK, sent, facts))
    own_kept = per_item_scope.current().own_kept
    assert own_kept == (ANA if read_back else None)
    ch = LocalCH(ddl("memory"), *ROWS)
    rows = await memory_repo.list_by_namespace(
        IDENTITY, scope=WHOLE_NAMESPACE, ch=ch, order_by="memory_key_asc", own_kept=own_kept
    )
    kept = [("kept", "Ana")] if read_back else []
    assert sorted((r.memory_key, r.user_id) for r in rows) == sorted(
        [("both", "-"), ("plain", "-"), *kept]
    )
    row = await memory_repo.get_by_key(
        IDENTITY, "kept", scope=WHOLE_NAMESPACE, ch=ch, own_kept=own_kept
    )
    assert (row is not None) is read_back
    keys = ["kept", "other-writer", "other-person", "labelled"]
    bulk = await memory_repo.get_many_by_keys(
        IDENTITY, keys, scope=WHOLE_NAMESPACE, ch=ch, own_kept=own_kept
    )
    assert [(r.memory_key, r.user_id) for r in bulk] == kept


@_LOCAL
@pytest.mark.asyncio
async def test_a_bulk_read_takes_each_keys_row_as_the_get_does(shadow_read: None) -> None:
    ch = LocalCH(ddl("memory"), *ROWS)
    keys = ["plain", "kept", "other-writer", "other-person", "labelled", "both"]

    async def read(own_kept: OwnKept | None) -> dict[str, tuple[str, str]]:
        rows = await memory_repo.get_many_by_keys(
            IDENTITY, keys, scope=WHOLE_NAMESPACE, ch=ch, own_kept=own_kept
        )
        return {r.memory_key: (r.namespace, r.user_id) for r in rows}

    assert await read(None) == {"plain": (NS, "-"), "both": (NS, "-")}
    assert await read(ANA) == {
        "plain": (NS, "-"),
        "kept": (SHADOW, "Ana"),
        "both": (NS, "-"),
    }


# ---------------------------------------------------------------- the delete


def _kept_row(**overrides: Any) -> Any:
    base = {
        "namespace": SHADOW,
        "user_id": "Ana",
        "actor": "human:ana",
        "input_namespaces": ["user:ana#kept"],
    }
    return SimpleNamespace(**{**base, **overrides})


@pytest.fixture
def ana(monkeypatch: pytest.MonkeyPatch, shadow_read: None) -> SimpleNamespace:
    """A request whose scope reads the shadow, whose every keyed read answers the row
    `found`; `asked` holds the identity and kept rows of each read."""
    state = SimpleNamespace(found=_kept_row(), asked=[])

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        state.asked.append((identity, kw.get("own_kept"), kw.get("own_kept_only")))
        return state.found

    monkeypatch.setattr(handlers, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    return state


@pytest.mark.asyncio
async def test_only_the_callers_own_kept_row_is_its_kept_row(ana: SimpleNamespace) -> None:
    async def kept_row(identity: Any = IDENTITY) -> Any:
        return await handlers._own_kept_row(identity, "kept", ANA, strong=True)

    assert await kept_row() is ana.found
    # Read alone, so a row of the named user never hides it.
    assert ana.asked == [(IDENTITY, ANA, True)]
    for other in (
        _kept_row(namespace=NS),
        _kept_row(actor="human:bo"),
        _kept_row(input_namespaces=["user:bo#kept"]),
        _kept_row(user_id="-"),  # the named user's own row: the lookups found it already
    ):
        ana.found = other
        assert await kept_row() is None, other
    # Under the wildcard agent it is read under any agent, as memory.get serves it.
    ana.found, ana.asked = _kept_row(), []
    wild = IDENTITY.model_copy(update={"agent": "*"})
    assert await kept_row(wild) is ana.found
    assert ana.asked == [(wild, ANA, True)]


def test_the_callers_kept_rows_are_its_persons_and_its_writers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.app import per_item_facts

    monkeypatch.setattr(run_reads, "person_read_as", lambda auth: "Ana")
    # The person as the token names it: its kept entry lower-cases it.
    assert per_item_facts.caller_own_kept(object(), "human:ana") == OwnKept("Ana", "human:ana")
    assert per_item_facts.caller_own_kept(None, "human:ana") is None
    assert per_item_facts.caller_own_kept(object(), "") is None
    monkeypatch.setattr(run_reads, "person_read_as", lambda auth: "")
    assert per_item_facts.caller_own_kept(object(), "human:ana") is None


@pytest.fixture
def deleting(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A delete whose key lookups answer `user_row` (the named user's) and `kept` (the
    caller's own kept row); `steps` records each refusal check and each tombstone, with
    the versions the caller is not served that it leaves to after the answer, in order,
    `kept_of` whether each row, by its user, was removed as a kept version, and `pairs`
    the (agent, user) of each pair read."""
    from server.memory.domain.labels import Pair

    state = SimpleNamespace(
        user_row=None, kept=_kept_row(memory_key="k"), hidden=(), steps=[], kept_of={}, pairs=[]
    )

    async def key_pair(identity: Any, key: str, **kw: Any) -> Any:
        state.pairs.append((identity.agent, identity.user_id))
        row = state.user_row if identity.user_id == "-" and identity.agent != "*" else None
        hidden = state.hidden if identity.user_id == "-" else ()
        return Pair(served=row, hidden=hidden, live=() if row is None else (row,))

    async def delete_unserved(rows: Any, asked: Any, *, judge: bool, beside: Any = None) -> None:
        state.steps.append(("unserved", [r.user_id for r in rows], asked.agent, judge))

    async def own_kept_row(identity: Any, key: str, own_kept: OwnKept, **kw: Any) -> Any:
        assert own_kept == ANA
        return state.kept

    async def removable(existing: Any, pair: Any, *, kept: bool) -> list[Any]:
        state.steps.append(("check", existing.user_id))
        state.kept_of[existing.user_id] = kept
        return []

    async def tombstone_key(existing: Any, others: Any, pair: Any, *, kept: bool, **kw: Any) -> Any:
        state.steps.append(("tombstone", existing.user_id))
        assert state.kept_of[existing.user_id] is kept
        if rows := kw["hidden"].rows:
            state.steps.append(("leaving", [r.user_id for r in rows], kw["hidden"].asked.agent))
        return (len(state.steps), 1, 0)

    monkeypatch.setattr(handlers.labels, "key_pair", key_pair)
    monkeypatch.setattr(handlers, "_own_kept_row", own_kept_row)
    monkeypatch.setattr(handlers, "_removable", removable)
    monkeypatch.setattr(handlers, "_tombstone_key", tombstone_key)
    monkeypatch.setattr(handlers, "_delete_unserved", delete_unserved)
    monkeypatch.setattr(handlers, "caller_own_kept", lambda auth, actor: ANA)
    monkeypatch.setattr(handlers, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(handlers, "writer_actor", lambda: "human:ana")
    monkeypatch.setattr(
        handlers,
        "_identity_of",
        lambda row: IDENTITY.model_copy(update={"user_id": row.user_id}),
    )
    return state


@pytest.mark.asyncio
async def test_a_delete_takes_the_callers_kept_row_with_the_users_row(
    deleting: SimpleNamespace,
) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput

    deleting.user_row = SimpleNamespace(
        namespace=NS, user_id="-", actor="human:ana", memory_key="k", input_namespaces=[]
    )
    body = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key="k")
    out = await handlers.handle_memory_delete_op(body)
    # Both rows are checked before either is tombstoned, the named user's row first.
    assert deleting.steps == [
        ("check", "-"),
        ("check", "Ana"),
        ("tombstone", "-"),
        ("tombstone", "Ana"),
    ]
    assert (out.tombstoned, out.version, out.dependents_tombstoned) == (True, 3, 2)
    # The kept row is a kept version: it goes alone, leaving the key's shared version, and
    # no version of its key is read to go with it.
    assert deleting.kept_of == {"-": False, "Ana": True}
    assert deleting.pairs == [("a", "-")]


def _protected() -> Exception:
    """A protection placed on the kept row since the delete's own check (423)."""
    from server.memory.domain.protection import MemoryProtectedError

    return MemoryProtectedError("k", "pin", "delete", memory_id="kept", version=1)


def _outbox_down() -> Exception:
    from server.core.errors import GovernanceOutboxUnavailable

    return GovernanceOutboxUnavailable()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal", [_outbox_down, _protected], ids=["a refused record", "a protection placed since"]
)
async def test_a_refusal_of_the_kept_row_does_not_say_nothing_changed(
    deleting: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, refusal: Any
) -> None:
    """Fails when the delete, whose user's row went, answers the refusal of the caller's
    own kept row, its record or its tombstone: governance_outbox_unavailable and a 4xx say
    nothing changed, and the user's row is gone."""
    from server.core.errors import BackendUnavailableError
    from server.memory.api.models_crud import MemoryDeleteInput

    async def tombstone_key(existing: Any, *_: Any, **__: Any) -> Any:
        if existing.user_id == "Ana":
            raise refusal()
        deleting.steps.append(("tombstone", existing.user_id))
        return (1, 0, 0)

    monkeypatch.setattr(handlers, "_tombstone_key", tombstone_key)
    deleting.user_row = SimpleNamespace(
        namespace=NS, user_id="-", actor="human:ana", memory_key="k", input_namespaces=[]
    )
    body = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key="k")
    with pytest.raises(BackendUnavailableError) as raised:
        await handlers.handle_memory_delete_op(body)
    assert type(raised.value) is BackendUnavailableError
    assert deleting.steps[-1] == ("tombstone", "-")


@pytest.mark.asyncio
async def test_a_delete_takes_the_kept_row_where_the_user_serves_none(
    deleting: SimpleNamespace,
) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput

    body = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key="k")
    out = await handlers.handle_memory_delete_op(body)
    assert deleting.steps == [("check", "Ana"), ("tombstone", "Ana")]
    assert out.tombstoned is True
    assert deleting.kept_of == {"Ana": True}
    # The user's key, under the agent named and then any agent; none of the kept row's.
    assert deleting.pairs == [("a", "-"), ("*", "-")]


@pytest.mark.asyncio
async def test_only_the_delete_op_reaches_the_callers_kept_row(
    deleting: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The forget step of memory.set_from_messages deletes under every agent and session, and
    memory.apply at the version it read: in process, neither reaches the kept row."""
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.api.ops_crud import memory_delete

    async def held_by_no_one(*a: Any, **kw: Any) -> str:
        return ""

    monkeypatch.setattr(handlers, "_held_by_another_user", held_by_no_one)
    forget = MemoryDeleteInput(org=ORG, namespace=NS, agent="*", session_id="-", memory_key="k")
    assert (await handlers.handle_memory_delete(forget)).tombstoned is False
    assert deleting.steps == []
    deleting.user_row = SimpleNamespace(
        namespace=NS, user_id="-", actor="human:ana", memory_key="k", version=4
    )
    monkeypatch.setattr(handlers, "assert_head_at", lambda row, version: None)
    body = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key="k")
    await handlers.handle_memory_delete(body, expected_version=4)
    assert deleting.steps == [("check", "-"), ("tombstone", "-")]
    # The op takes it with the user's row.
    deleting.steps.clear()
    await memory_delete.handler(body)
    assert deleting.steps == [
        ("check", "-"),
        ("check", "Ana"),
        ("tombstone", "-"),
        ("tombstone", "Ana"),
    ]


@pytest.mark.asyncio
async def test_a_delete_where_the_user_serves_none_leaves_its_unserved_versions_to_the_kept_row(
    deleting: SimpleNamespace,
) -> None:
    """The user named holds only versions the caller is not served: a delete of a missing
    key would remove them after its answer, and so does one that finds only the caller's
    kept row, whose removal is handed them, filed under the scope the key was looked up
    in, so it judges the key as if they were gone and leaves them to after the answer."""
    from server.memory.api.models_crud import MemoryDeleteInput

    deleting.hidden = (SimpleNamespace(namespace=NS, agent="a", user_id="-", session_id="-"),)
    body = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key="k")
    await handlers.handle_memory_delete_op(body)
    assert deleting.steps == [
        ("check", "Ana"),
        ("tombstone", "Ana"),
        ("leaving", ["-"], "*"),
    ]
    # Beside a row of the user it is served, they stay, as a delete of that row leaves them.
    deleting.steps.clear()
    deleting.user_row = SimpleNamespace(
        namespace=NS, user_id="-", actor="human:ana", memory_key="k", input_namespaces=[]
    )
    await handlers.handle_memory_delete_op(body)
    assert [step[0] for step in deleting.steps] == ["check", "check", "tombstone", "tombstone"]


@_LOCAL
@pytest.mark.asyncio
async def test_a_delete_of_a_key_the_user_holds_too_leaves_the_get_nothing(
    monkeypatch: pytest.MonkeyPatch, shadow_read: None
) -> None:
    """The 'both' key: the named user's row and Ana's newer kept row. A read of both answers
    the user's row first; the delete's lookup of the kept row alone still finds the kept
    row, so the automatic get after the delete serves neither."""
    from server.memory.api.models_crud import MemoryDeleteInput, MemoryGetInput

    local = LocalCH(ddl("memory"), *ROWS)
    tombstoned: list[tuple[str, str]] = []

    async def removable(existing: Any, pair: Any, **kw: Any) -> list[Any]:
        return []

    async def tombstone_key(existing: Any, others: Any, pair: Any, **kw: Any) -> Any:
        tombstoned.append((existing.namespace, existing.user_id))
        local.setup.append(
            _row(
                existing.memory_key,
                namespace=existing.namespace,
                user=existing.user_id,
                entries=tuple(existing.input_namespaces),
                version=existing.version + 1,
                tombstoned=True,
            )
        )
        return (existing.version + 1, 0, 0)

    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    monkeypatch.setattr(handlers, "_removable", removable)
    monkeypatch.setattr(handlers, "_tombstone_key", tombstone_key)
    monkeypatch.setattr(handlers, "caller_own_kept", lambda auth, actor: ANA)
    monkeypatch.setattr(handlers, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(handlers, "writer_actor", lambda: ANA.actor)
    get = MemoryGetInput(org=ORG, namespace=NS, agent="a", memory_key="both")

    async def got() -> tuple[str, str] | None:
        row = await handlers._point_lookup(IDENTITY, get, own_kept=ANA)
        return None if row is None else (row.namespace, row.user_id)

    assert await got() == (NS, "-")
    body = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key="both")
    assert (await handlers.handle_memory_delete_op(body)).tombstoned is True
    assert tombstoned == [(NS, "-"), (SHADOW, "ana")]
    assert await got() is None


# A label set of the shadow the reader does not read: a version of it is hidden.
HIDDEN = 8
# What a tombstone writes over the row it deletes; it carries every other column.
_TOMBSTONE_WRITES = frozenset(
    {"version", "updated_at", "tombstoned_at", "expires_at", "source_trace"}
)


def _stored(namespace: str, user: str, **cols: Any) -> dict[str, Any]:
    """Ana's procedure at key k under `namespace` and `user`, as loom.memory stores it, with
    `cols` in place of the columns they name."""
    key = cols.get("memory_key", "k")
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": "a",
        "user_id": user,
        "session_id": "-",
        "memory_key": key,
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{user}/{key}")),
        "memory_type": "procedural",
        "value": '{"situation": "a deploy fails", "steps": ["check the logs"]}',
        "version": 1,
        "status": "active",
        "requires_review": 0,
        "actor": ANA.actor,
        "input_namespaces": [],
        "label_set_id": SET if namespace == SHADOW else 0,
        **cols,
    }


def _stored_kept(**cols: Any) -> dict[str, Any]:
    """Ana's kept row of key k, filed under her user, with `cols` as in `_stored`."""
    return _stored(SHADOW, "ana", input_namespaces=["user:ana#kept"], **cols)


def _stored_hidden() -> dict[str, Any]:
    """Another writer's version of key k under the named user '-', of a label set Ana does
    not read: one she is not served."""
    return _stored(SHADOW, "-", memory_type="semantic", actor="human:bo", label_set_id=HIDDEN)


def _summary(namespace: str, **cols: Any) -> dict[str, Any]:
    """A summary under `namespace` and the named user '-' built from key k, with `cols` as
    in `_stored`."""
    return _stored(
        namespace,
        "-",
        memory_key="summary",
        memory_type="semantic",
        value="deploys fail until the logs are checked",
        tags=["consolidated", "src:k"],
        **cols,
    )


def _heads(store: MemoryStore) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Every head of the in-process table by (namespace, user, key)."""
    return {(r["namespace"], r["user_id"], r["memory_key"]): r for r in store.final().values()}


def _assert_tombstone(head: dict[str, Any], stored: dict[str, Any]) -> None:
    """`head` is the tombstone of `stored`: drawn above it, with every column as stored but
    those a tombstone writes."""
    assert head["tombstoned_at"] is not None
    assert head["version"] > stored["version"]
    carried = {c: v for c, v in head.items() if c not in _TOMBSTONE_WRITES}
    assert carried == {c: v for c, v in stored.items() if c not in _TOMBSTONE_WRITES}


def _kept_reads(monkeypatch: pytest.MonkeyPatch, store: MemoryStore) -> list[tuple[str, str]]:
    """The in-process table's key reads, with what the store does not model: the kept term,
    the key's liveness and the summaries that cite a key. `own_kept_only` reads the
    shadow's rows of the identity's agent and session that Ana wrote and whose label holds
    her kept entry, under any user (`own_kept_sql`), where the request reads such a row
    (`own_kept_read`); a key is live while a version of it is that its delete does not
    remove after the answer (`leaving`), and a summary cites it while live and tagged with
    it. Returns the (agent, user) of each pair read, the key's
    versions under both names."""
    plain = store.get_by_key
    pairs: list[tuple[str, str]] = []

    async def get_by_key(
        identity: Any, key: str, *, own_kept: Any = None, own_kept_only: bool = False, **kw: Any
    ) -> Any:
        if not own_kept_only:
            return await plain(identity, key, **kw)
        label = await label_scope.scope(identity.org, [identity.namespace])
        own_kept = own_kept_read(own_kept, label, identity.namespace)
        rows = [
            r
            for r in store.final().values()
            if own_kept is not None
            and (r["org"], r["namespace"], r["memory_key"]) == (identity.org, SHADOW, key)
            and (r["agent"], r["session_id"]) == (identity.agent, identity.session_id)
            and r["actor"] == own_kept.actor
            and label_scope.kept_entry(own_kept.person) in r["input_namespaces"]
            and r["tombstoned_at"] is None
        ]
        return memory_repo._hydrate({**rows[0], "value_text": rows[0]["value"]}) if rows else None

    async def live_heads_of_key(identity: Any, key: str, **kw: Any) -> Any:
        pairs.append((identity.agent, identity.user_id))
        return await store.live_heads_of_key(identity, key, **kw)

    async def live_source_keys(
        org: str, namespace: str, keys: list[str], *, leaving: Any = (), **_: Any
    ) -> set[str]:
        gone = {(r.namespace, r.agent, r.user_id, r.session_id, r.memory_key) for r in leaving}
        return {
            r["memory_key"]
            for r in store.final().values()
            if r["memory_key"] in keys
            and r["tombstoned_at"] is None
            and tuple(r[c] for c in ("namespace", "agent", "user_id", "session_id", "memory_key"))
            not in gone
        }

    async def summaries_of(org: str, namespace: str, key: str, **_: Any) -> dict[Any, Any]:
        return {
            identity_key(r): r
            for r in store.final().values()
            if {"consolidated", f"src:{key}"} <= set(r["tags"]) and r["tombstoned_at"] is None
        }

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "live_heads_of_key", live_heads_of_key)
    monkeypatch.setattr(memory_repo, "live_source_keys", live_source_keys)
    monkeypatch.setattr(lifecycle, "live_source_keys", live_source_keys)
    monkeypatch.setattr(lifecycle, "consolidated_dependents_of", summaries_of)
    return pairs


def _retired(monkeypatch: pytest.MonkeyPatch, *, summaries: bool = True) -> list[tuple[str, str]]:
    """Records what a tombstone retires with it, as (what, namespace), in place of retiring
    it: its vectors, the key's procedure run ledger and, with `summaries`, the judgement of
    the summaries that cite the key. Without `summaries` that judgement runs unrecorded."""
    retired: list[tuple[str, str]] = []

    def recorder(what: str, answer: Any = None) -> Any:
        async def record(org: str, namespace: str, *_a: Any, **_kw: Any) -> Any:
            retired.append((what, namespace))
            return answer

        return record

    monkeypatch.setattr(memory_repo, "tombstone_embeddings_for_key", recorder("vectors"))
    monkeypatch.setattr(memory_repo, "delete_procedure_runs_by_key", recorder("procedure_runs"))
    if summaries:
        monkeypatch.setattr(
            memory_repo, "downgrade_consolidated_dependents", recorder("summaries", (0, 0))
        )
    return retired


async def _delete_as_ana(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, rows: list[dict[str, Any]]
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Store `rows`, then delete key k through the op under the named user '-', as Ana,
    and run the delete's tasks: the heads as stored, before the delete."""
    from server.memory.api.models_crud import MemoryDeleteInput

    store.insert("loom.memory", rows)
    before = {k: dict(r) for k, r in _heads(store).items()}
    monkeypatch.setattr(handlers, "caller_own_kept", lambda auth, actor: ANA)
    monkeypatch.setattr(handlers, "writer_actor", lambda: ANA.actor)
    body = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key="k")
    assert (await handlers.handle_memory_delete_op(body)).tombstoned is True
    await after_write.drain()
    return before


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, shadow_read: None) -> MemoryStore:
    """The in-process loom.memory (`tests.unit.memory_store`) behind the delete."""
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    return store


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.asyncio
async def test_a_delete_takes_the_users_row_and_the_kept_row_as_a_kept_version(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, shared: bool
) -> None:
    """Fails when the delete of the named user's row, through the op, leaves Ana's kept
    row of the key, takes her shared version of it under the target with the kept row, or
    retires what follows the key (its run ledger, the summaries that cite it) again with
    the kept row while that shared version lives: the kept row takes only its own vectors,
    and no version of the key is read to go with it. With no shared version, the ledger
    and the summaries go with the kept row too, as for any delete."""
    pairs = _kept_reads(monkeypatch, store)
    retired = _retired(monkeypatch)
    shared_rows = [_stored(NS, "ana")] if shared else []
    rows = [_stored(NS, "-"), _stored_kept(), *shared_rows]
    before = await _delete_as_ana(monkeypatch, store, rows)
    heads = _heads(store)
    for gone in ((NS, "-", "k"), (SHADOW, "ana", "k")):
        _assert_tombstone(heads[gone], before[gone])
    # The named user's row is no kept version: what follows the key goes with it.
    user_row = [("vectors", NS), ("procedure_runs", NS), ("summaries", NS)]
    if shared:
        assert heads[(NS, "ana", "k")] == before[(NS, "ana", "k")]
        assert retired == [*user_row, ("vectors", SHADOW)]
    else:
        kept_row = [("vectors", SHADOW), ("procedure_runs", NS), ("summaries", SHADOW)]
        assert retired == [*user_row, *kept_row]
    assert pairs == [("a", "-")]


@pytest.mark.asyncio
async def test_a_delete_where_the_user_serves_none_leaves_the_shared_version_and_the_keys_state(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore
) -> None:
    """Fails when the delete of Ana's kept row, where the named user holds no row, takes
    her shared version of the key with it, or retires the key's run ledger or judges the
    summaries that cite it while that version lives: only the kept row's own vectors go,
    and only the user's key is read, under the agent named and then any agent."""
    pairs = _kept_reads(monkeypatch, store)
    retired = _retired(monkeypatch)
    rows = [_stored_kept(), _stored(NS, "ana")]
    before = await _delete_as_ana(monkeypatch, store, rows)
    heads = _heads(store)
    _assert_tombstone(heads[(SHADOW, "ana", "k")], before[(SHADOW, "ana", "k")])
    assert heads[(NS, "ana", "k")] == before[(NS, "ana", "k")]
    assert retired == [("vectors", SHADOW)]
    assert pairs == [("a", "-"), ("*", "-")]


@pytest.mark.parametrize("hidden", [True, False])
@pytest.mark.asyncio
async def test_a_delete_where_the_user_serves_none_judges_the_key_by_what_stays(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, hidden: bool
) -> None:
    """Fails when the outcome of deleting Ana's kept row, where the named user holds only
    a version she is not served, depends on that version. Removed after the answer, it is
    judged gone by the kept row's removal, so no version of the key is live: the ledger
    goes and the summary, none of whose sources lives, is tombstoned, as with no hidden
    version. Judged live, it would keep the key's run ledger and the summary Ana reads
    that cites the key. The summary is judged over the in-process table."""
    _kept_reads(monkeypatch, store)
    retired = _retired(monkeypatch, summaries=False)
    rows = [_stored_kept(), *([_stored_hidden()] if hidden else []), _summary(NS)]
    before = await _delete_as_ana(monkeypatch, store, rows)
    heads = _heads(store)
    gone = [(SHADOW, "ana", "k"), *([(SHADOW, "-", "k")] if hidden else [])]
    for key in gone:
        _assert_tombstone(heads[key], before[key])
    assert [k for k, r in heads.items() if k[2] == "k" and r["tombstoned_at"] is None] == []
    assert heads[(NS, "-", "summary")]["tombstoned_at"] is not None
    # The kept row's vectors and the key's run ledger, then the hidden version's vectors.
    assert retired == [
        ("vectors", SHADOW),
        ("procedure_runs", NS),
        *([("vectors", SHADOW)] if hidden else []),
    ]


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.asyncio
async def test_a_delete_where_the_user_serves_none_judges_an_unserved_summary_once(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, shared: bool
) -> None:
    """Fails when the delete of Ana's kept row, where the named user holds only a version
    she is not served, judges a summary she is not served that cites the key twice:
    downgraded while the kept row lives, then tombstoned. With no version of the key left,
    one judgement tombstones it and the summary Ana reads; beside her shared version of the
    key, one judgement downgrades it and leaves the summary she reads as stored."""
    _kept_reads(monkeypatch, store)
    _retired(monkeypatch, summaries=False)
    judged: list[bool] = []
    judge = memory_repo.downgrade_consolidated_dependents

    async def judging(*a: Any, leave_served: bool = False, **kw: Any) -> tuple[int, int]:
        judged.append(leave_served)
        return await judge(*a, leave_served=leave_served, **kw)

    monkeypatch.setattr(memory_repo, "downgrade_consolidated_dependents", judging)
    served, unserved = _summary(NS), _summary(SHADOW, label_set_id=HIDDEN)
    shared_rows = [_stored(NS, "ana")] if shared else []
    rows = [_stored_kept(), _stored_hidden(), served, unserved, *shared_rows]
    before = await _delete_as_ana(monkeypatch, store, rows)
    heads = _heads(store)
    seen, unseen = heads[(NS, "-", "summary")], heads[(SHADOW, "-", "summary")]
    if shared:
        # The judgement leaves the summaries Ana reads.
        assert judged == [True]
        assert seen == before[(NS, "-", "summary")]
        assert (unseen["status"], unseen["tombstoned_at"]) == ("conflicted", None)
        assert unseen["tags"] == ["consolidated", "src:k", "stale-source:k"]
    else:
        assert judged == [False]
        assert len(store.history(served["memory_id"])) == 2
        # Each tombstone carries its summary's stored status and tags: none was downgraded.
        for head, stored in ((seen, served), (unseen, unserved)):
            assert head["tombstoned_at"] is not None
            assert (head["status"], head["tags"]) == (stored["status"], stored["tags"])
    # As stored, then written once.
    assert len(store.history(unserved["memory_id"])) == 2


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("_write_tombstone_row", "tombstone insert failed"),
        # Every step inside it fails open: a stand-in for a failure after the tombstone.
        ("_retire_followers", "failure after the tombstone"),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_removal_of_the_kept_row_leaves_the_unserved_version_to_a_retry(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore, step: str, error: str, shared: bool
) -> None:
    """Fails when the kept row's removal fails and the version Ana is not served goes all
    the same, or a summary that cites the key is judged: the delete raises having judged
    none, and that version, which goes after the answer only once the removal is in,
    stays for the retry. A failed tombstone insert leaves the kept row live, so the retry
    deletes it as the first delete would have. A failure after the tombstone
    (`_retire_followers` raising stands in for one) leaves no kept row, so the retry
    removes the version as a delete of a missing key does, leaving the summary Ana reads.
    Either way the summary she is not served is judged once: downgraded beside her shared
    version of the key, and tombstoned as stored with no version of the key left."""
    from server.memory.api.models_crud import MemoryDeleteInput

    _kept_reads(monkeypatch, store)
    _retired(monkeypatch, summaries=False)
    original = getattr(handlers, step)

    async def failing(existing: Any, **kw: Any) -> None:
        if existing.user_id == "ana":
            raise RuntimeError(error)
        await original(existing, **kw)

    monkeypatch.setattr(handlers, step, failing)
    served, unserved = _summary(NS), _summary(SHADOW, label_set_id=HIDDEN)
    shared_rows = [_stored(NS, "ana")] if shared else []
    rows = [_stored_kept(), _stored_hidden(), served, unserved, *shared_rows]
    with pytest.raises(RuntimeError, match=error):
        await _delete_as_ana(monkeypatch, store, rows)
    await after_write.drain()
    heads = _heads(store)
    kept_live = step == "_write_tombstone_row"
    assert heads[(SHADOW, "-", "k")]["tombstoned_at"] is None
    assert (heads[(SHADOW, "ana", "k")]["tombstoned_at"] is None) is kept_live
    assert len(store.history(served["memory_id"])) == len(store.history(unserved["memory_id"])) == 1
    monkeypatch.setattr(handlers, step, original)
    body = MemoryDeleteInput(org=ORG, namespace=NS, agent="a", memory_key="k")
    assert (await handlers.handle_memory_delete_op(body)).tombstoned is kept_live
    await after_write.drain()
    heads = _heads(store)
    assert [k for k, r in heads.items() if k[1] != "ana" and k[2] == "k"] == [(SHADOW, "-", "k")]
    assert heads[(SHADOW, "-", "k")]["tombstoned_at"] is not None
    unseen = heads[(SHADOW, "-", "summary")]
    if shared:
        assert (unseen["status"], unseen["tombstoned_at"]) == ("conflicted", None)
        assert unseen["tags"] == ["consolidated", "src:k", "stale-source:k"]
    else:
        assert unseen["tombstoned_at"] is not None
        assert (unseen["status"], unseen["tags"]) == (unserved["status"], unserved["tags"])
    # As stored, then written once; the summary Ana reads is judged with the kept row alone.
    assert len(store.history(unserved["memory_id"])) == 2
    assert len(store.history(served["memory_id"])) == (2 if kept_live and not shared else 1)


@pytest.mark.asyncio
async def test_a_refused_delete_of_the_kept_row_leaves_the_users_unserved_version(
    monkeypatch: pytest.MonkeyPatch, store: MemoryStore
) -> None:
    """Fails when a delete that a lock on Ana's kept row refuses, where the named user
    holds only a version she is not served, removes that version before the refusal: the
    op answers 423, and no row is written, so the version is still live."""
    from fastapi import HTTPException

    _kept_reads(monkeypatch, store)
    rows = [_stored_kept(lock_mode="no_delete"), _stored_hidden()]
    with pytest.raises(HTTPException) as refused:
        await _delete_as_ana(monkeypatch, store, rows)
    assert refused.value.status_code == 423
    assert len(store.versions) == len(rows)
    assert _heads(store)[(SHADOW, "-", "k")]["tombstoned_at"] is None


# ---------------------------------------------------------------- the handlers


@pytest.mark.asyncio
async def test_a_get_takes_the_kept_row_once_both_reads_of_the_user_miss(
    monkeypatch: pytest.MonkeyPatch, shadow_read: None
) -> None:
    """The named user's row under another agent answers before the kept row, as the delete
    finds them."""
    from server.memory.api.models_crud import MemoryGetInput

    asked: list[tuple[str, OwnKept | None]] = []
    found: dict[str, Any] = {}

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        asked.append((identity.agent, kw.get("own_kept")))
        return found.get(identity.agent if kw.get("own_kept") is None else "kept")

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(handlers, "request_scope", lambda: WHOLE_NAMESPACE)
    body = MemoryGetInput(org=ORG, namespace=NS, agent="a", memory_key="k")
    assert await handlers._point_lookup(IDENTITY, body, own_kept=ANA) is None
    assert asked == [("a", None), ("*", None), ("a", ANA)]
    found["kept"] = _kept_row()
    assert await handlers._point_lookup(IDENTITY, body, own_kept=ANA) is found["kept"]
    # The user's row under another agent answers first, and no kept row is read.
    asked.clear()
    found["*"] = SimpleNamespace(user_id="-", namespace=NS)
    assert await handlers._point_lookup(IDENTITY, body, own_kept=ANA) is found["*"]
    assert asked == [("a", None), ("*", None)]
    asked.clear()
    wild = IDENTITY.model_copy(update={"agent": "*"})
    await handlers._point_lookup(wild, body, own_kept=ANA)
    assert asked == [("*", ANA)]


def test_the_score_list_widens_its_own_user_predicate_alone(unbound_scope: None) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query

    shadowed = LabelScope(targets=(NS,), shadows={SHADOW: (SET,)}, kept_person_entries=KEPT)
    body = MemoryListInput(org=ORG, namespace=NS, agent="a", sort_by="score")
    params: dict[str, Any] = {}
    plain = query._score_identity(body, params, shadowed)
    assert plain == (
        ["agent = {agent:String}", "user_id = {uid:String}"],
        ["agent = {agent:String}", "user_id = {uid:String}"],
        ["session_id = {sid:String}"],
        None,
    )
    per_item_scope.bind(per_item_scope.PerItemScope(Items.ADMITTED, Rows.ADMITTED, own_kept=ANA))
    writer, statement, sessions, own_kept = query._score_identity(body, params, shadowed)
    assert writer == plain[0] and sessions == plain[2] and own_kept == ANA
    assert statement == ["agent = {agent:String}", user_sql("-", NS, ANA, {})]
    assert params["kept_entry"] == "user:ana#kept"
    every = body.model_copy(update={"user_id": "*"})
    assert query._score_identity(every, {}, shadowed)[1:] == (
        ["agent = {agent:String}"],
        ["session_id = {sid:String}"],
        None,
    )
    # A read of no label set of the shadow reads no kept row.
    assert query._score_identity(body, {}, LabelScope(targets=(NS,)))[3] is None


@_LOCAL
@pytest.mark.asyncio
async def test_the_score_list_answers_one_row_per_key_and_counts_the_keys(
    monkeypatch: pytest.MonkeyPatch, shadow_read: None, unbound_scope: None
) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import per_item_marks, query

    ch = LocalCH(ddl("memory"), ddl("memory_reinforcement"), *ROWS)
    paged: list[tuple[str, str]] = []
    counted: list[tuple[str, str]] = []

    async def entries(input: Any, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> list[Any]:
        paged[:] = sorted((r["memory_key"], r["user_id"]) for r in rows)
        # Every column a label is built from (`labels.view_of`).
        assert all({"input_namespaces", "reach_removed"} <= r.keys() for r in rows)
        return []

    async def unchanged(input: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Under Postgres each row's head is read by its own name (`served_rows_counted`).
        counted[:] = sorted((r["memory_key"], r["namespace"]) for r in rows)
        return rows

    async def no_refs(*a: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(query, "get_client", lambda: ch)
    monkeypatch.setattr(query, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(query, "_counted_page", unchanged)
    monkeypatch.setattr(query, "_score_entries", entries)
    monkeypatch.setattr(query, "_instruction_refs", no_refs)
    monkeypatch.setattr(per_item_marks, "writer_actor", lambda: ANA.actor)
    body = MemoryListInput(org=ORG, namespace=NS, agent="a", sort_by="score")
    served = {"include_duplicates": True, "include_superseded": True, "include_proposed": True}
    ids = {"ref_states": None, "id_prefix": "", "applies": "", "ended_lineages": []}
    ids |= {"merged": [], "private_tag": None}

    async def listed() -> tuple[list[tuple[str, str]], int]:
        out = await query._list_by_score(body, None, served, ids, None)  # type: ignore[arg-type]
        return list(paged), out.total

    assert await listed() == ([("both", "-"), ("plain", "-")], 2)
    per_item_scope.bind(per_item_scope.PerItemScope(Items.ADMITTED, Rows.ADMITTED, own_kept=ANA))
    assert await listed() == ([("both", "-"), ("kept", "Ana"), ("plain", "-")], 3)
    assert counted == [("both", NS), ("kept", SHADOW), ("plain", NS)]


@pytest.mark.asyncio
async def test_the_score_list_marks_its_answer_for_the_rows_the_authority_still_serves(
    monkeypatch: pytest.MonkeyPatch, shadow_read: None, unbound_scope: None
) -> None:
    """Under Postgres the page's head check drops a row the authority no longer serves: the
    answer is marked for the rows it carries, as the recency path marks its page."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import per_item_marks, query

    page = [{"memory_id": "gone", "namespace": SHADOW}, {"memory_id": "live", "namespace": NS}]
    ch = RecordingCH(strict=False).on("ORDER BY helped DESC", page)
    marked: list[list[str]] = []

    async def served(org: str, namespace: str, rows: list[dict[str, Any]]) -> list[Any]:
        marked.append([r["memory_id"] for r in rows])
        return rows

    async def authority(input: Any, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [r for r in rows if r["memory_id"] != "gone"]

    async def no_entries(*a: Any, **kw: Any) -> list[Any]:
        return []

    async def no_refs(*a: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(query, "get_client", lambda: ch)
    monkeypatch.setattr(query, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(query, "_counted_page", authority)
    monkeypatch.setattr(query, "_score_entries", no_entries)
    monkeypatch.setattr(query, "_instruction_refs", no_refs)
    monkeypatch.setattr(per_item_marks, "served", served)
    body = MemoryListInput(org=ORG, namespace=NS, agent="a", sort_by="score")
    flags = {"include_duplicates": True, "include_superseded": True, "include_proposed": True}
    ids = {"ref_states": None, "id_prefix": "", "applies": "", "ended_lineages": []}
    ids |= {"merged": [], "private_tag": None}
    await query._list_by_score(body, None, flags, ids, None)  # type: ignore[arg-type]
    assert marked == [["live"]]
