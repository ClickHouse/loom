"""working_memory.* under the Postgres authority: each write is one transaction on the
block's Postgres row, with no lease and no ClickHouse statement, and every read reads
Postgres (server/memory/store/pg_working_memory.py)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import label_scope, lease_writes, pg, pg_code_repos
from server.core.errors import DerivationPendingError, ValidationError
from server.core.label_scope import ItemRef, LabelScope, label_identity
from server.core.set_ids import pg_int64, set_id
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_working_memory import (
    WorkingMemoryAppendInput,
    WorkingMemoryDeleteInput,
    WorkingMemoryGetInput,
    WorkingMemoryRenderInput,
    WorkingMemoryReplaceInput,
    WorkingMemorySetInput,
)
from server.memory.app import labels, scratchpad
from server.memory.app import working_memory as wm
from server.memory.domain.labels import LabelSet
from server.memory.store import label_sets_pg, pg_working_memory, refusals, rows

pytestmark = pytest.mark.asyncio

IDENTITY = {
    "org": "o",
    "namespace": "n",
    "agent": "a",
    "user_id": "u",
    "session_id": "s",
    "run_id": "r",
}
KEY = (*IDENTITY.values(), "notes")
SHADOW_KEY = ("o", "n~derived", *KEY[2:])
# The names a block is read under: its namespace and the namespace's derived shadow.
NAMES = ["n", "n~derived"]
AT = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)


class NoClickHouse:
    """A ClickHouse client that fails on any statement."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a Postgres-mode working-memory call used ClickHouse ({name})")


class Store:
    """Postgres with one table of blocks, by key: each transaction works on a copy that
    its commit keeps. `held` makes the refusal try-lock fail, as while an erasure page
    runs; `fail_at` raises at the statement it names or at COMMIT. `sets` holds the label
    sets a write's transaction stored."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, ...], dict[str, Any]] = {}
        self.statements: list[str] = []
        self.sets: list[tuple[Any, ...]] = []
        self.held = False
        self.fail_at = ""

    def _run(self, sql: str) -> None:
        self.statements.append(sql)
        if self.fail_at and self.fail_at in sql:
            raise pg.PostgresUnavailableError("Postgres went away")

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        rows = {k: dict(v) for k, v in self.rows.items()}
        sets = list(self.sets)
        self.statements.append("BEGIN")
        yield _Conn(self, rows, sets)
        self.statements.append("COMMIT")
        if self.fail_at == "COMMIT":
            raise pg.PostgresUnavailableError("the commit's answer was lost", outcome_unknown=True)
        self.rows, self.sets = rows, sets

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        """A block read: every row under the names `$2` holds, whatever else it names."""
        self._run(sql)
        if "FROM loom.working_memory" not in sql:
            return []
        self.fetched = args
        return _under(self.rows, args[1])


def _under(rows: dict[tuple[str, ...], dict[str, Any]], names: list[str]) -> list[dict[str, Any]]:
    return [
        {**dict(zip(pg_working_memory.KEY, k, strict=True)), **v}
        for k, v in sorted(rows.items())
        if k[1] in names
    ]


class _Conn:
    def __init__(
        self,
        store: Store,
        rows: dict[tuple[str, ...], dict[str, Any]],
        sets: list[tuple[Any, ...]],
    ) -> None:
        self.store = store
        self.rows = rows
        self.sets = sets

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.store._run(sql)
        assert sql == refusals._TRY_SHARED
        return not self.store.held

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.store._run(sql)
        assert sql == pg_working_memory._HEADS
        return [r for r in _under(self.rows, args[1]) if r["block_key"] == args[6]]

    async def execute(self, sql: str, *args: Any) -> str:
        self.store._run(sql)
        key = tuple(args[:7])
        if sql == pg_working_memory._LOCK:
            placeholder = {
                "content": "",
                "char_limit": 1,
                "version": pg_working_memory._PLACEHOLDER_VERSION,
                "created_at": AT,
                "updated_at": AT,
                **label_scope.head_defaults(),
            }
            self.rows.setdefault(key, placeholder)
        elif sql == pg_working_memory._PUT:
            content, char_limit, created, version, inputs, set_id, removed, run = args[7:]
            self.rows[key] = {
                "content": content,
                "char_limit": char_limit,
                "created_at": created or self.rows.get(key, {}).get("created_at") or AT,
                "updated_at": AT,
                "version": version,
                "input_namespaces": inputs,
                "label_set_id": set_id,
                "reach_removed": removed,
                "derived_from_run": run,
            }
        elif sql == pg_working_memory._DELETE:
            for name in args[1]:
                self.rows.pop((args[0], name, *args[2:6], args[6]), None)
        elif sql == label_sets_pg._SET:
            self.sets.append(args)
        return ""


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", s.transaction)
    monkeypatch.setattr(pg, "fetch", s.fetch)
    monkeypatch.setattr(wm, "get_client", NoClickHouse)

    def no_lease(*_: Any, **__: Any) -> Any:
        raise AssertionError("a Postgres-mode working-memory write took the block's lease")

    monkeypatch.setattr(lease_writes, "fenced_many", no_lease)
    return s


def _input(model: Any, **fields: Any) -> Any:
    return model(**IDENTITY, block_key="notes", **fields)


def _shapes(store: Store) -> list[str]:
    """Each statement by its first words, the refusal locks named."""
    names = {
        refusals._TRY_SHARED: "try refusal locks",
        pg_working_memory._LOCK: "INSERT ... ON CONFLICT DO UPDATE ... WHERE false",
        pg_working_memory._HEADS: "SELECT heads FOR UPDATE",
        pg_working_memory._PUT: "INSERT ... ON CONFLICT DO UPDATE",
        pg_working_memory._DELETE: "DELETE",
        label_sets_pg._SET: "INSERT label set",
    }
    return [
        names.get(s, s.split()[0])
        for s in store.statements
        if not s.startswith(("SET LOCAL", "SELECT pg_advisory_xact_lock"))
    ]


async def test_set_append_and_replace_are_one_transaction_with_no_lease(store: Store) -> None:
    out = await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="one"))
    write = [
        "BEGIN",
        "try refusal locks",
        "INSERT ... ON CONFLICT DO UPDATE ... WHERE false",
        "SELECT heads FOR UPDATE",
        "INSERT ... ON CONFLICT DO UPDATE",
        "COMMIT",
    ]
    assert _shapes(store) == write
    first = out.version
    assert store.rows[KEY]["content"] == "one" and first > 0

    store.statements.clear()
    out = await wm.handle_working_memory_append(_input(WorkingMemoryAppendInput, addition="two"))
    assert _shapes(store) == write
    assert store.rows[KEY]["content"] == "one\ntwo" and out.version > first

    store.statements.clear()
    await wm.handle_working_memory_replace(_input(WorkingMemoryReplaceInput, old="one", new="1"))
    assert _shapes(store) == write
    assert store.rows[KEY]["content"] == "1\ntwo"


async def test_a_delete_removes_the_row_and_keeps_no_text(store: Store) -> None:
    await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="secret"))
    store.statements.clear()
    out = await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))
    assert out.deleted
    assert _shapes(store)[3:5] == ["SELECT heads FOR UPDATE", "DELETE"]
    assert store.rows == {}


async def test_a_delete_of_a_missing_block_rolls_its_placeholder_back(store: Store) -> None:
    out = await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))
    assert not out.deleted
    assert store.rows == {}


async def test_a_replace_of_a_missing_block_is_a_404_that_writes_nothing(store: Store) -> None:
    with pytest.raises(HTTPException) as e:
        await wm.handle_working_memory_replace(_input(WorkingMemoryReplaceInput, old="x"))
    assert e.value.status_code == 404
    assert store.rows == {}


async def test_the_version_is_over_the_head_and_a_new_block_draws_one(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wm, "next_version", lambda: 100)
    monkeypatch.setattr(rows, "next_version", lambda: 100)
    await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="a"))
    assert store.rows[KEY]["version"] == 100
    # A head from a clock ahead: the write stamps two above it.
    store.rows[KEY]["version"] = 500
    out = await wm.handle_working_memory_append(_input(WorkingMemoryAppendInput, addition="b"))
    assert out.version == 502


async def test_a_held_erasure_lock_refuses_the_write_before_any_row(store: Store) -> None:
    store.held = True
    with pytest.raises(refusals.RefusalLocked):
        await wm.handle_working_memory_append(_input(WorkingMemoryAppendInput, addition="x"))
    assert store.rows == {}
    assert pg_working_memory._LOCK not in store.statements


async def test_a_failure_before_the_commit_is_a_plain_503(store: Store) -> None:
    store.fail_at = pg_working_memory._PUT
    with pytest.raises(pg.PostgresUnavailableError) as e:
        await wm.handle_working_memory_append(_input(WorkingMemoryAppendInput, addition="x"))
    assert not e.value.extra.get("outcome_unknown")
    assert store.rows == {}


async def test_a_lost_commit_answer_says_to_read_the_block_before_resending(store: Store) -> None:
    store.fail_at = "COMMIT"
    with pytest.raises(pg.PostgresUnavailableError) as e:
        await wm.handle_working_memory_append(_input(WorkingMemoryAppendInput, addition="x"))
    assert e.value.status_code == 503
    assert e.value.extra["outcome_unknown"] is True
    assert "read the block before resending" in e.value.message


async def test_text_postgres_cannot_store_is_a_422(store: Store) -> None:
    with pytest.raises(ValidationError):
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition="nul \x00 here")
        )
    with pytest.raises(ValidationError):
        await wm.handle_working_memory_set(
            WorkingMemorySetInput(**{**IDENTITY, "user_id": "u\x00"}, block_key="k", content="c")
        )
    # The wire models refuse a lone surrogate; the store refuses one too.
    with pytest.raises(ValidationError):
        await pg_working_memory.write(
            IDENTITY,
            "notes",
            lambda rows: pg_working_memory.Decided({"namespace": "n", "content": "half \ud800"}),
        )
    assert store.rows == {}


async def test_get_and_render_read_postgres(store: Store) -> None:
    await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="hello"))
    store.rows[KEY]["updated_at"] = AT
    got = await wm.handle_working_memory_get(_input(WorkingMemoryGetInput))
    assert got.found and got.content == "hello"
    # The time a ClickHouse read returns: naive UTC to the second.
    assert got.updated_at == datetime(2026, 1, 2, 3, 4, 5)
    store.statements.clear()
    rendered = await wm.handle_working_memory_render(
        WorkingMemoryRenderInput(**IDENTITY, block_keys=["notes"], format="markdown")
    )
    assert rendered.rendered == "## notes\nhello"
    (sql,) = store.statements
    assert "ORDER BY block_key" in sql and "block_key = ANY($7::text[])" in sql
    assert store.fetched == ("o", NAMES, "a", "u", "s", "r", ["notes"], 20)


async def test_a_get_answers_a_block_the_label_scope_hides_as_missing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a get serves a block carrying a removal entry the reader does not hold,
    or answers a block that carries none as missing."""
    entry = "finance#0:default_label"

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"n": (entry,)})

    await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="hello"))
    monkeypatch.setattr(label_scope, "_loader", load)
    got = await wm.handle_working_memory_get(_input(WorkingMemoryGetInput))
    assert got.found and got.content == "hello"
    store.rows[KEY]["reach_removed"] = [entry]
    assert not (await wm.handle_working_memory_get(_input(WorkingMemoryGetInput))).found


def _labelled(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """A label scope of `n` that reads the shadow's `[r1#0]` and `[r1#0, r2#0]` sets; the
    sets noted stored after a commit."""
    readable = (set_id(["r1#0"]), set_id(["r1#0", "r2#0"]))

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={"n~derived": readable})

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()  # the shadow's sets carry no item

    noted: list[int] = []
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(labels, "items_of_set", no_items)
    monkeypatch.setattr(
        labels, "set_stored", lambda org, t, label: noted.append(label.label_set_id)
    )
    return noted


def _label(*entries: str) -> LabelSet:
    return LabelSet(entries=entries, reach_removed=(), writer_rule="person", writer_kind="person")


async def test_a_labelled_write_is_one_transaction_that_keeps_one_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the block is stored under its namespace, or the namespace keeps a row of
    it once the commit lands."""
    _labelled(monkeypatch)
    out = await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label("r1#0")
    )
    assert _shapes(store) == [
        "BEGIN",
        "try refusal locks",
        "INSERT ... ON CONFLICT DO UPDATE ... WHERE false",
        "SELECT heads FOR UPDATE",
        "INSERT ... ON CONFLICT DO UPDATE",
        "DELETE",
        "COMMIT",
    ]
    assert list(store.rows) == [SHADOW_KEY] and out.input_namespaces == ["r1"]
    row = store.rows[SHADOW_KEY]
    assert (row["content"], row["input_namespaces"]) == ("secret", ["r1#0"])
    assert row["label_set_id"] == pg_int64(set_id(["r1#0"]))
    got = await wm.handle_working_memory_get(_input(WorkingMemoryGetInput))
    assert got.found and got.content == "secret"


async def test_an_append_stores_the_union_set_with_its_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted = _labelled(monkeypatch)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label("r1#0")
    )
    store.statements.clear()
    out = await wm.handle_working_memory_append(
        _input(WorkingMemoryAppendInput, addition="more"), label=_label("r2#0")
    )
    union = set_id(["r1#0", "r2#0"])
    assert _shapes(store)[4:6] == ["INSERT label set", "INSERT ... ON CONFLICT DO UPDATE"]
    assert store.sets == [("o", "n~derived", pg_int64(union), ["r1#0", "r2#0"], "", 0, 0)]
    assert store.rows[SHADOW_KEY]["content"] == "secret\nmore"
    assert (out.input_namespaces, noted) == (["r1", "r2"], [union])


def _carrying_items(monkeypatch: pytest.MonkeyPatch, store: Store, moves: bool) -> list[int]:
    """A head in the shadow whose label set carries one item, a scope that lets it in,
    and the item set reads, each of which moves the head when `moves`."""
    carried = label_identity(("r1#0",), 9)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = {"n~derived": (carried,)}
        return LabelScope(targets=targets, shadows=shadows, per_item={"n~derived": {carried}})

    read: list[int] = []

    async def items_of_set(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        read.append(label_set)
        if moves:
            store.rows[SHADOW_KEY]["version"] += 2
        return 9, (ItemRef("acl-0123456789abcdef01234567", "doc://acme/a"),)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(labels, "items_of_set", items_of_set)
    store.rows[SHADOW_KEY] = {
        "content": "secret",
        "char_limit": 100,
        "created_at": AT,
        "updated_at": AT,
        "version": 5,
        "input_namespaces": ["r1#0"],
        "label_set_id": carried,
        "reach_removed": [],
        "derived_from_run": "",
    }
    return read


async def test_an_append_over_a_head_that_carries_items_keeps_them(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an append over a head whose label set carries items stores its row
    without them, or reads that set inside the transaction, which holds the block's row
    locked: the first transaction stops once it finds the head, the second writes."""
    read = _carrying_items(monkeypatch, store, moves=False)
    await wm.handle_working_memory_append(_input(WorkingMemoryAppendInput, addition="more"))
    assert read == [label_identity(("r1#0",), 9)]
    assert _shapes(store).count("BEGIN") == 2 and _shapes(store).count("COMMIT") == 1
    row = store.rows[SHADOW_KEY]
    assert (row["content"], row["label_set_id"]) == ("secret\nmore", read[0])
    assert store.sets == []  # the head's own set, stored with the head


async def test_an_append_whose_head_moved_while_it_settled_is_pending(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an append stores a label settled over a head another write replaced
    between its two transactions."""
    _carrying_items(monkeypatch, store, moves=True)
    with pytest.raises(DerivationPendingError):
        await wm.handle_working_memory_append(_input(WorkingMemoryAppendInput, addition="more"))
    assert store.rows[SHADOW_KEY]["content"] == "secret"


async def test_an_unlabelled_set_moves_the_block_back_to_its_namespace(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _labelled(monkeypatch)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label("r1#0")
    )
    store.statements.clear()
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="plain"), label=_label()
    )
    assert _shapes(store)[4:6] == ["INSERT ... ON CONFLICT DO UPDATE", "DELETE"]
    assert list(store.rows) == [KEY] and store.rows[KEY]["label_set_id"] == 0


async def test_a_delete_of_a_hidden_block_removes_it_and_answers_not_deleted(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _labelled(monkeypatch)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label("r1#0")
    )
    monkeypatch.setattr(label_scope, "_loader", None)  # a reader of `n` alone
    assert not (await wm.handle_working_memory_get(_input(WorkingMemoryGetInput))).found
    out = await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))
    assert out.deleted is False and store.rows == {}


async def test_a_key_postgres_cannot_store_is_never_read(store: Store) -> None:
    got = await wm.handle_working_memory_get(
        WorkingMemoryGetInput(**{**IDENTITY, "run_id": "r\x00"}, block_key="notes")
    )
    assert not got.found
    assert store.statements == []


async def test_the_run_read_names_the_run_index(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)
    await scratchpad.run_rows(None, "o", "n", "r", limit=5)
    (sql,) = store.statements
    assert "run_id = $3 AND run_id <> '-'" in sql
    assert "ORDER BY updated_at DESC, block_key LIMIT $4" in sql
    assert "namespace = ANY($2::text[])" in sql
    assert store.fetched == ("o", NAMES, "r", 5)


async def test_the_session_read_names_the_user_and_agent_only_when_given(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)
    await scratchpad._session_rows(None, "o", "n", agent="", user_id="", session_id="-", limit=20)
    await scratchpad._session_rows(None, "o", "n", agent="a", user_id="u", session_id="s", limit=20)
    open_axes, named = store.statements
    assert "session_id = $3 AND run_id = '-' ORDER BY" in open_axes
    assert "session_id = $3 AND run_id = '-' AND user_id = $4 AND agent = $5" in named
    assert store.fetched == ("o", NAMES, "s", "u", "a", 20)


async def test_a_bounded_read_scope_narrows_every_scratchpad_read(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = ReadFilters(scope="own_session", user_id="u", session_id="s")
    monkeypatch.setattr(scratchpad, "request_scope", lambda: own)
    await scratchpad.run_rows(None, "o", "n", "r", limit=5)
    run, fetched = store.statements[-1], store.fetched
    await scratchpad._session_rows(None, "o", "n", agent="a", user_id="", session_id="-", limit=20)
    session = store.statements[-1]
    assert "AND user_id = $4 AND session_id = $5 ORDER BY" in run
    assert fetched == ("o", NAMES, "r", "u", "s", 5)
    assert "AND agent = $4 AND user_id = $5 AND session_id = $6 ORDER BY" in session
    assert store.fetched == ("o", NAMES, "-", "a", "u", "s", 20)


async def test_an_export_counts_the_blocks_it_leaves_behind_in_postgres(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli import instance_export

    asked: list[tuple[Any, ...]] = []

    async def counts(table: str, orgs: list[str], keys: list[str] | None) -> list[dict[str, Any]]:
        asked.append((table, orgs, keys))
        return [{"org": "o", "namespace": "n", "n": 2}] if table == "loom.working_memory" else []

    async def no_repos(*_: Any) -> list[dict[str, Any]]:
        return []  # the repository registry's head, read apart from these counts

    monkeypatch.setattr(instance_export, "_pg_counts", counts)
    monkeypatch.setattr(pg_code_repos, "active_entries", no_repos)

    class Counts:
        def __init__(self) -> None:
            self.sql: list[str] = []

        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            self.sql.append(sql)
            if "UNION ALL" not in sql:
                return []
            return [
                {"kind": "conversations", "org": "o", "namespace": "n", "n": 1},
                {"kind": "memories", "org": "o", "namespace": "n", "n": 5},
            ]

    ch = Counts()
    left = await instance_export._left_behind(ch, ["o"], {"o": ["n"]})
    assert "loom.working_memory" not in ch.sql[-1]
    assert ("loom.working_memory", ["o"], ["o/n", "o/"]) in asked
    assert [(r["kind"], r["n"]) for r in left["rows"]] == [
        ("conversations", 1),
        ("memories", 5),
        ("working_memory", 2),
    ]
