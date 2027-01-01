"""working_memory.* under the Postgres authority: each write is one transaction on the
block's Postgres row, with no lease and no ClickHouse statement, and every read reads
Postgres (server/memory/store/pg_working_memory.py)."""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import grant_cache, label_scope, lease_writes, pg, pg_code_repos, request_work
from server.core.errors import DerivationPendingError, ErasureUnfinished, ValidationError
from server.core.label_scope import ItemRef, LabelScope, label_identity
from server.core.set_ids import pg_int64, set_id
from server.erasure.domain import stored_hold
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_working_memory import (
    DEFAULT_CHAR_LIMIT,
    WorkingMemoryAppendInput,
    WorkingMemoryDeleteInput,
    WorkingMemoryGetInput,
    WorkingMemoryRenderInput,
    WorkingMemoryReplaceInput,
    WorkingMemorySetInput,
)
from server.memory.app import labels, scratchpad
from server.memory.app import working_memory as wm
from server.memory.domain.labels import LabelSet, Resolved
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


def _label(*entries: str) -> LabelSet:
    return LabelSet(entries=entries, reach_removed=(), writer_rule="person", writer_kind="person")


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
        # The unfinished erasures the ledger read lists.
        self.erasures: list[tuple[str, str]] = []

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
        """A block read: every row under the names `$2` holds for the block's pair read,
        else under every name the read binds, whatever else it tests."""
        self._run(sql)
        if "FROM loom.working_memory" not in sql:
            return []
        self.fetched = args
        if pg_working_memory._NAMES_WHERE in sql:
            return _under(self.rows, args[1])
        return _under(self.rows, [n for a in args for n in (a if isinstance(a, list) else [a])])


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
        if sql == stored_hold.PG_OPEN:
            return [{"scope_type": t, "scope_value": v} for t, v in self.store.erasures]
        if sql == label_sets_pg._SET:
            # A set already held answers no row, as `ON CONFLICT ... WHERE removed` does.
            held = any(s[:3] == args[:3] for s in self.sets)
            self.sets.append(args)
            return [] if held else [1]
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
    out = await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="one"), label=_label()
    )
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
    out = await wm.handle_working_memory_append(
        _input(WorkingMemoryAppendInput, addition="two"), label=_label()
    )
    assert _shapes(store) == write
    assert store.rows[KEY]["content"] == "one\ntwo" and out.version > first

    store.statements.clear()
    await wm.handle_working_memory_replace(
        _input(WorkingMemoryReplaceInput, old="one", new="1"), label=_label()
    )
    assert _shapes(store) == write
    assert store.rows[KEY]["content"] == "1\ntwo"


async def test_an_append_and_a_replace_keep_the_label_a_stored_block_carries(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _labelled(monkeypatch)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="one"), label=_label("r1#0")
    )
    await wm.handle_working_memory_append(
        _input(WorkingMemoryAppendInput, addition="two"), label=_label()
    )
    await wm.handle_working_memory_replace(
        _input(WorkingMemoryReplaceInput, old="one", new="1"), label=_label()
    )
    assert list(store.rows) == [SHADOW_KEY]
    row = store.rows[SHADOW_KEY]
    assert (row["content"], row["input_namespaces"]) == ("1\ntwo", ["r1#0"])
    assert row["label_set_id"] == pg_int64(set_id(["r1#0"]))


async def test_a_delete_removes_the_row_and_keeps_no_text(store: Store) -> None:
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label()
    )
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
        await wm.handle_working_memory_replace(
            _input(WorkingMemoryReplaceInput, old="x"), label=_label()
        )
    assert e.value.status_code == 404
    assert store.rows == {}


async def test_the_version_is_over_the_head_and_a_new_block_draws_one(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wm, "next_version", lambda: 100)
    monkeypatch.setattr(rows, "next_version", lambda: 100)
    await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="a"), label=_label())
    assert store.rows[KEY]["version"] == 100
    # A head from a clock ahead: the write stamps two above it.
    store.rows[KEY]["version"] = 500
    out = await wm.handle_working_memory_append(
        _input(WorkingMemoryAppendInput, addition="b"), label=_label()
    )
    assert out.version == 502


async def test_a_held_erasure_lock_refuses_the_write_before_any_row(store: Store) -> None:
    store.held = True
    with pytest.raises(refusals.RefusalLocked):
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition="x"), label=_label()
        )
    assert store.rows == {}
    assert pg_working_memory._LOCK not in store.statements


@pytest.mark.erasure_hold
@pytest.mark.parametrize("erasure", [("namespace", "n"), ("namespace_list", '["n"]')])
async def test_an_unfinished_erasure_of_the_namespace_refuses_the_write_before_any_row(
    store: Store, erasure: tuple[str, str]
) -> None:
    """Read after the refusal locks, which an erasure page takes alone, so a write the read
    lets through commits before the page deletes; the shadow's rows go with the namespace."""
    store.erasures = [erasure]
    with pytest.raises(ErasureUnfinished, match="waits for an unfinished erasure"):
        await wm.handle_working_memory_set(
            _input(WorkingMemorySetInput, content="x"), label=_label()
        )
    assert store.rows == {}
    # The ledger read follows the refusal locks, and nothing follows it.
    shapes = _shapes(store)
    assert shapes[shapes.index("try refusal locks") :] == ["try refusal locks", "SELECT"]


# Fails when a Postgres delete waits for an erasure: it writes no text, and the erasure
# deletes the same rows.
@pytest.mark.erasure_hold
async def test_an_unfinished_erasure_of_the_namespace_leaves_a_delete_to_run(
    store: Store,
) -> None:
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label()
    )
    store.erasures = [("namespace", "n")]
    store.statements.clear()
    out = await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))
    assert out.deleted and store.rows == {}
    assert stored_hold.PG_OPEN not in store.statements
    assert "DELETE" in _shapes(store)


@pytest.mark.erasure_hold
async def test_a_user_s_or_a_session_s_erasure_leaves_the_write_to_land(store: Store) -> None:
    store.erasures = [("user_id", "u"), ("session", '{"namespace": "n", "session_id": "s"}')]
    await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="x"), label=_label())
    assert [r["content"] for r in store.rows.values()] == ["x"]


async def test_a_write_is_accepted_at_its_commit_and_a_lost_commit_is_not(store: Store) -> None:
    """loom.write_trace's acceptance: stamped once the commit returned."""
    with request_work.http_owner({}):
        bag = request_work.begin()
        await wm.handle_working_memory_set(
            _input(WorkingMemorySetInput, content="one"), label=_label()
        )
    assert bag.accepted_at is not None
    assert "working_memory.commit" in bag.span_ms
    store.fail_at = "COMMIT"
    with request_work.http_owner({}):
        bag = request_work.begin()
        with pytest.raises(pg.PostgresUnavailableError):
            await wm.handle_working_memory_append(
                _input(WorkingMemoryAppendInput, addition="x"), label=_label()
            )
    assert bag.accepted_at is None


async def test_a_failure_before_the_commit_is_a_plain_503(store: Store) -> None:
    store.fail_at = pg_working_memory._PUT
    with pytest.raises(pg.PostgresUnavailableError) as e:
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition="x"), label=_label()
        )
    assert not e.value.extra.get("outcome_unknown")
    assert store.rows == {}


async def test_a_lost_commit_answer_says_to_read_the_block_before_resending(store: Store) -> None:
    store.fail_at = "COMMIT"
    with pytest.raises(pg.PostgresUnavailableError) as e:
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition="x"), label=_label()
        )
    assert e.value.status_code == 503
    assert e.value.extra["outcome_unknown"] is True
    assert "read the block before resending" in e.value.message


async def test_text_postgres_cannot_store_is_a_422(store: Store) -> None:
    with pytest.raises(ValidationError):
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition="nul \x00 here"), label=_label()
        )
    with pytest.raises(ValidationError):
        await wm.handle_working_memory_set(
            WorkingMemorySetInput(**{**IDENTITY, "user_id": "u\x00"}, block_key="k", content="c"),
            label=_label(),
        )
    # The wire models refuse a lone surrogate; the store refuses one too.
    with pytest.raises(ValidationError):
        await pg_working_memory.write(
            IDENTITY,
            "notes",
            lambda rows: pg_working_memory.Decided(
                {"namespace": "n", "content": "half \ud800"}, None
            ),
        )
    assert store.rows == {}


@pytest.mark.parametrize("option", ["error", "compact"])
@pytest.mark.parametrize(
    "text",
    [{"addition": "y\x00" * 10}, {"addition": "y" * 20, "separator": "\x00"}],
    ids=["addition", "separator"],
)
async def test_an_overflowing_append_of_text_postgres_cannot_store_archives_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, text: dict[str, str], option: str
) -> None:
    """Fails when an append past `char_limit` whose addition or separator holds a NUL
    character answers the size refusal, which names `on_overflow="compact"`, or, sent
    with that option, enters the archive's lease or archives the block's oldest text
    before the store refuses its row: each answers what the store answers an append that
    fits."""
    from server.memory.app import offload_heads

    archived: list[str] = []
    entered = 0

    @asynccontextmanager
    async def lease(names: list[str], **_: Any) -> AsyncIterator[Any]:
        nonlocal entered
        entered += 1
        yield lambda value: None

    async def fetch(org: str, namespace: str, blob_key: str) -> None:
        return None

    async def offload(identity: Any, **kwargs: Any) -> None:
        archived.append(kwargs["text"])

    monkeypatch.setattr(lease_writes, "fenced_many", lease)
    monkeypatch.setattr(offload_heads, "fetch", fetch)
    monkeypatch.setattr(offload_heads, "offload", offload)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="x" * 190, char_limit=200), label=_label()
    )
    block = dict(store.rows[KEY])
    with pytest.raises(ValidationError) as fits:
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition="\x00"), label=_label()
        )

    with pytest.raises(ValidationError) as refused:
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, **text, on_overflow=option), label=_label()
        )
    assert refused.value.message == fits.value.message
    assert entered == 0 and archived == [] and store.rows[KEY] == block


@pytest.mark.parametrize("option", ["error", "compact"])
async def test_an_addition_over_the_default_limit_to_a_missing_block_is_refused_for_its_size(
    store: Store, option: str
) -> None:
    """Fails when an addition to a missing block is checked against the default
    `char_limit` after the store sees its text: one longer than the limit, with a NUL
    character in it, answers what the store answers one that fits. Fails too when its
    size refusal names `on_overflow="compact"`, as a missing block has nothing to
    archive, whatever the option; when one of exactly the default limit is refused for
    its size; or when either writes a row or takes a lease (`store`)."""
    limit = DEFAULT_CHAR_LIMIT
    at_limit = "\x00" + "y" * (limit - 1)

    with pytest.raises(ValidationError) as fits:
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition=at_limit, on_overflow=option), label=_label()
        )
    with pytest.raises(ValidationError) as stores:
        pg_working_memory.refuse_unstorable_content(at_limit)
    assert fits.value.message == stores.value.message

    with pytest.raises(HTTPException) as over:
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition=at_limit + "y", on_overflow=option),
            label=_label(),
        )
    assert over.value.status_code == 422
    assert over.value.detail == {
        "code": "WORKING_MEMORY_LIMIT_EXCEEDED",
        "message": f"working-memory content length {limit + 1} exceeds char_limit {limit}",
        "value_length": limit + 1,
        "char_limit": limit,
    }
    assert store.rows == {}


async def test_get_and_render_read_postgres(store: Store) -> None:
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="hello"), label=_label()
    )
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
    assert "SELECT DISTINCT ON (block_key)" in sql
    assert "(namespace = ANY($6::text[])) AND block_key = ANY($7::text[])" in sql
    assert "ORDER BY block_key, version DESC LIMIT $8" in sql
    assert store.fetched == ("o", "a", "u", "s", "r", ["n"], ["notes"], 20)


async def test_a_get_answers_a_block_the_label_scope_hides_as_missing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a get serves a block carrying a removal entry the reader does not hold,
    or answers a block that carries none as missing."""
    entry = "finance#0:default_label"

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"n": (entry,)})

    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="hello"), label=_label()
    )
    monkeypatch.setattr(label_scope, "_loader", load)
    got = await wm.handle_working_memory_get(_input(WorkingMemoryGetInput))
    assert got.found and got.content == "hello"
    store.rows[KEY]["reach_removed"] = [entry]
    assert not (await wm.handle_working_memory_get(_input(WorkingMemoryGetInput))).found


def _labelled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A label scope of `n` that reads the shadow's `[r1#0]` and `[r1#0, r2#0]` sets; the
    targets whose shadow's sets were announced after a commit."""
    readable = (set_id(["r1#0"]), set_id(["r1#0", "r2#0"]))

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={"n~derived": readable})

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()  # the shadow's sets carry no item

    noted: list[str] = []

    async def set_stored(org: str, target: str) -> None:
        noted.append(target)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(labels, "items_of_set", no_items)
    monkeypatch.setattr(labels, "set_stored", set_stored)
    return noted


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
    assert (out.input_namespaces, noted) == (["r1", "r2"], ["n"])


async def test_a_union_set_is_announced_when_stored_or_its_commit_lost_and_not_when_held(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when another process is left reading the shadow's sets without a union set
    that may have landed, or a write that stored no set moves the watermark."""
    noted = _labelled(monkeypatch)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label("r1#0")
    )
    store.fail_at = "COMMIT"
    with pytest.raises(pg.PostgresUnavailableError):
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition="more"), label=_label("r2#0")
        )
    assert noted == ["n"]
    store.fail_at = ""
    store.sets = [("o", "n~derived", pg_int64(set_id(["r1#0", "r2#0"])), ["r1#0", "r2#0"], "")]
    await wm.handle_working_memory_append(
        _input(WorkingMemoryAppendInput, addition="more"), label=_label("r2#0")
    )
    assert noted == ["n"] and store.rows[SHADOW_KEY]["content"] == "secret\nmore"


def _carrying_items(monkeypatch: pytest.MonkeyPatch, store: Store, moves: bool) -> list[int]:
    """A head in the shadow whose label set carries one item, a scope that lets it in,
    the item set reads, each of which moves the head when `moves`, and a write settled
    `labelled` over the head's items, whose item set is stored as set 9."""
    carried = label_identity(("r1#0",), 9)

    async def resolve(ctx: Any, found: Any, person: str, requested: str, revising: Any) -> Any:
        return Resolved("labelled", tuple(sorted(set(found))))

    async def item_set_for(org: str, items: Any) -> int:
        return 9

    async def record_items(org: str, settled: LabelSet) -> None:
        store.statements.append("INSERT item set")

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    monkeypatch.setattr(labels, "_resolve", resolve)
    monkeypatch.setattr(labels, "item_set_for", item_set_for)
    monkeypatch.setattr(labels, "record_items", record_items)
    monkeypatch.setattr(labels.namespace_labels, "facts", facts)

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
    locked: the first transaction stops once it finds the head, the item set is stored
    between the two, and the second writes the row with its label set."""
    read = _carrying_items(monkeypatch, store, moves=False)
    await wm.handle_working_memory_append(
        _input(WorkingMemoryAppendInput, addition="more"), label=_label("r1#0")
    )
    assert read == [label_identity(("r1#0",), 9)]
    shapes = _shapes(store)
    # The new label set is announced after the commit, in a transaction of its own.
    assert shapes[: shapes.index("COMMIT")].count("BEGIN") == 2 and shapes.count("COMMIT") == 1
    row = store.rows[SHADOW_KEY]
    assert (row["content"], row["label_set_id"]) == ("secret\nmore", read[0])
    first, second = [i for i, s in enumerate(store.statements) if s == "BEGIN"][:2]
    assert first < store.statements.index("INSERT item set") < second
    assert store.sets == [("o", "n~derived", pg_int64(read[0]), ["r1#0"], "", pg_int64(9), 1)]


async def test_an_append_whose_head_moved_while_it_settled_is_pending(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an append stores a label settled over a head another write replaced
    between its two transactions."""
    _carrying_items(monkeypatch, store, moves=True)
    with pytest.raises(DerivationPendingError):
        await wm.handle_working_memory_append(
            _input(WorkingMemoryAppendInput, addition="more"), label=_label("r1#0")
        )
    assert store.rows[SHADOW_KEY]["content"] == "secret"


async def test_a_set_its_own_reads_settled_stores_its_removals_before_the_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write whose own per-item reads settled its label stores its row
    without the removal entries that label carries, which the target's summary then
    lacks, stores its label set apart from the row's transaction, or opens a transaction
    that locks the block's row before its label is settled, which a set that replaces the
    text settles over no head."""
    noted = _labelled(monkeypatch)
    item = ItemRef("acl-0123456789abcdef01234567", "doc://acme/a")
    removal = "wm-settled#3:everyone"
    label = dataclasses.replace(
        _label("r1#0"),
        reach_removed=(removal,),
        items=(item,),
        item_set_id=9,
        resolved=Resolved("labelled", (item,)),
    )

    async def record_items(org: str, settled: LabelSet) -> None:
        store.statements.append("INSERT item set")

    async def insert_removals(org: str, target: str, keys: Any, *, actor: str) -> None:
        store.statements.append(f"INSERT removals {target} {list(keys)}")

    async def changed(*_: Any, **__: Any) -> None:
        return None

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        # The removal names the namespace at the incarnation it holds.
        return {n: NamespaceLabelFacts(incarnation=3 if n == "wm-settled" else 0) for n in names}

    async def live_removals(org: str, target: str) -> frozenset[Any]:
        return frozenset()

    monkeypatch.setattr(labels.namespace_labels, "facts", facts)
    monkeypatch.setattr(labels.namespace_labels, "live_removals", live_removals)
    monkeypatch.setattr(labels, "record_items", record_items)
    monkeypatch.setattr(label_sets_pg, "insert_removals", insert_removals)
    monkeypatch.setattr(grant_cache, "changed", changed)
    await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="x"), label=label)
    done = store.statements
    removals = done.index(f"INSERT removals n {[('wm-settled', 3, 'everyone')]}")
    assert done.count("BEGIN") == 1
    assert done.index("INSERT item set") < removals < done.index("BEGIN")
    assert done.index("BEGIN") < done.index(pg_working_memory._PUT)
    assert _shapes(store)[-4:] == [
        "INSERT label set",
        "INSERT ... ON CONFLICT DO UPDATE",
        "DELETE",
        "COMMIT",
    ]
    carried = label_identity(("r1#0",), 9)
    assert store.sets == [("o", "n~derived", pg_int64(carried), ["r1#0"], "", pg_int64(9), 1)]
    assert store.rows[SHADOW_KEY]["reach_removed"] == [removal]
    assert noted == ["n"]


async def test_a_settled_label_an_erasure_made_stale_stores_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write whose own per-item reads settled a label computed before an
    erasure of a namespace it names stores its item set or opens the transaction that
    stores its label set with the row: the erasure's step may have read what the name
    reaches already, and the row would stay after it."""
    _labelled(monkeypatch)
    item = ItemRef("acl-0123456789abcdef01234567", "doc://acme/a")
    label = dataclasses.replace(
        _label("r1#0"), items=(item,), item_set_id=9, resolved=Resolved("labelled", (item,))
    )

    async def record_items(org: str, settled: LabelSet) -> None:
        store.statements.append("INSERT item set")

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts(incarnation=7 if n == "r1" else 0) for n in names}

    monkeypatch.setattr(labels.namespace_labels, "facts", facts)
    monkeypatch.setattr(labels, "record_items", record_items)
    with pytest.raises(DerivationPendingError) as e:
        await wm.handle_working_memory_set(_input(WorkingMemorySetInput, content="x"), label=label)
    assert str(e.value) == labels.LABEL_ERASED_TEXT
    assert store.statements == [] and store.sets == [] and SHADOW_KEY not in store.rows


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


async def test_the_render_and_scratchpad_reads_resolve_each_block_over_admitted_rows(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read takes its limit before the label condition or before one row per
    block, so a hidden row, or a block's second row, takes a place of the limit; or tests
    the stored set ids unsigned."""
    _labelled(monkeypatch)
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)
    await wm.handle_working_memory_render(WorkingMemoryRenderInput(**IDENTITY))
    await scratchpad.run_rows(None, "o", "n", "r", limit=5)
    render, run = store.statements
    shadow = "(namespace = $7::text AND label_set_id = ANY($8::bigint[]))"
    assert f"(namespace = ANY($6::text[]) OR {shadow}) ORDER BY block_key" in render
    assert render.startswith("SELECT DISTINCT ON (block_key) ")
    assert render.endswith("ORDER BY block_key, version DESC LIMIT $9")
    block = "agent, user_id, session_id, run_id, block_key"
    assert f"SELECT * FROM (SELECT DISTINCT ON ({block}) {block}," in run
    assert f"ORDER BY {block}, version DESC) b ORDER BY updated_at DESC, block_key LIMIT $6" in run
    ids = [pg_int64(set_id(["r1#0"])), pg_int64(set_id(["r1#0", "r2#0"]))]
    assert store.fetched == ("o", "r", ["n"], "n~derived", ids, 5)


async def test_the_scratchpad_reads_note_a_shadow_block_with_its_set(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a block the scratchpad serves from the shadow is left out of the run's
    record, noted twice when the session read answers its key again, or noted with its set
    id signed as Postgres stores it."""
    _labelled(monkeypatch)
    noted: list[tuple[str, int]] = []

    def note(namespace: str, *, label_set_id: Any, reach_removed: Any) -> None:
        noted.append((namespace, label_set_id))

    monkeypatch.setattr(request_work, "note_served_row", note)
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label("r1#0")
    )
    out = await scratchpad.load("o", "n", "a", "u", "s", "r", max_chars=2000, ch=object())
    assert out is not None and out.rendered == "## notes\nsecret"
    assert noted == [("n~derived", set_id(["r1#0"]))]


async def test_a_key_that_fits_only_under_the_namespace_stays_readable_and_writable(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a block whose key Postgres indexes under its namespace but not under the
    namespace's shadow, 8 bytes longer, reads as missing or refuses an unlabelled write, or
    a labelled write of it is stored."""
    _labelled(monkeypatch)
    # The key's other columns and `notes` take 10 bytes: the key is at the bound.
    at_bound = {**IDENTITY, "run_id": "r" * (pg.KEY_MAX_BYTES - 10)}
    plain = WorkingMemorySetInput(**at_bound, block_key="notes", content="plain")
    await wm.handle_working_memory_set(plain, label=_label())
    got = await wm.handle_working_memory_get(WorkingMemoryGetInput(**at_bound, block_key="notes"))
    assert got.found and got.content == "plain"
    secret = WorkingMemorySetInput(**at_bound, block_key="notes", content="secret")
    with pytest.raises(ValidationError):
        await wm.handle_working_memory_set(secret, label=_label("r1#0"))
    assert [r["content"] for r in store.rows.values()] == ["plain"]


async def test_the_run_read_names_the_run_index(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)
    await scratchpad.run_rows(None, "o", "n", "r", limit=5)
    (sql,) = store.statements
    assert "org = $1 AND run_id = $2 AND run_id <> '-' AND (namespace = ANY($3::text[]))" in sql
    assert "ORDER BY updated_at DESC, block_key LIMIT $4" in sql
    assert store.fetched == ("o", "r", ["n"], 5)


async def test_the_session_read_names_the_user_and_agent_only_when_given(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)
    await scratchpad._session_rows(None, "o", "n", agent="", user_id="", session_id="-", limit=20)
    await scratchpad._session_rows(None, "o", "n", agent="a", user_id="u", session_id="s", limit=20)
    open_axes, named = store.statements
    assert "session_id = $2 AND run_id = '-' AND (namespace = ANY($3::text[]))" in open_axes
    assert (
        "session_id = $2 AND run_id = '-' AND user_id = $3 AND agent = $4 AND (namespace" in named
    )
    assert store.fetched == ("o", "s", "u", "a", ["n"], 20)


async def test_a_bounded_read_scope_narrows_every_scratchpad_read(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = ReadFilters(scope="own_session", user_id="u", session_id="s")
    monkeypatch.setattr(scratchpad, "request_scope", lambda: own)
    await scratchpad.run_rows(None, "o", "n", "r", limit=5)
    run, fetched = store.statements[-1], store.fetched
    await scratchpad._session_rows(None, "o", "n", agent="a", user_id="", session_id="-", limit=20)
    session = store.statements[-1]
    assert "AND user_id = $3 AND session_id = $4 AND (namespace = ANY(" in run
    assert fetched == ("o", "r", "u", "s", ["n"], 5)
    assert "AND agent = $3 AND user_id = $4 AND session_id = $5 AND (namespace = ANY(" in session
    assert store.fetched == ("o", "-", "a", "u", "s", ["n"], 20)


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
    # The count statement; the skills' acts are read apart (`_SKILL_ACTS`).
    (legs,) = [s for s in ch.sql if "UNION ALL" in s]
    assert "loom.working_memory" not in legs
    assert ("loom.working_memory", ["o"], ["o/n", "o/"]) in asked
    assert [(r["kind"], r["n"]) for r in left["rows"]] == [
        ("conversations", 1),
        ("memories", 5),
        ("working_memory", 2),
    ]


@pytest.mark.parametrize("admitted", [True, False], ids=["served", "hidden"])
async def test_a_delete_of_a_served_labelled_block_makes_its_request_touch_one(
    store: Store, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """Fails when the delete of a labelled block its caller is served leaves the request's
    ledger row its key (`request_work.touched_labelled`), or the delete of one hidden
    from the caller, which it is served none of, marks it."""
    _labelled(monkeypatch)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="secret"), label=_label("r1#0")
    )
    if not admitted:
        monkeypatch.setattr(label_scope, "_loader", None)  # a reader of `n` alone
    with request_work.bind(request_work.RequestWork()):
        out = await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))
        assert (out.deleted, request_work.touched_labelled()) == (admitted, admitted)
    assert store.rows == {}


# --- a person's kept block beside the shared one ---------------------------------------------

X = "x@example.com"
KEPT = ("r1#0", label_scope.kept_entry(X))
KEPT_SET = set_id(KEPT)


def _as(monkeypatch: pytest.MonkeyPatch, person: str) -> None:
    """A label scope of `n` whose shadow holds x's kept set, readable by x alone, and a
    request that reads as `person` under per-item rows."""
    from server.core.per_item_scope import Rows

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=targets,
            shadows={"n~derived": (KEPT_SET,) if person == X else ()},
            kept={"n~derived": frozenset({KEPT_SET})},
        )

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(labels, "items_of_set", no_items)
    monkeypatch.setattr(labels, "_reader", lambda: (person, Rows.ADMITTED))


async def _content(monkeypatch: pytest.MonkeyPatch, person: str) -> str | None:
    _as(monkeypatch, person)
    got = await wm.handle_working_memory_get(_input(WorkingMemoryGetInput))
    return got.content if got.found else None


async def _beside(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared block under `n`, then x's kept block under the shadow beside it."""
    _as(monkeypatch, "y@example.com")
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="the team's plan"), label=_label()
    )
    _as(monkeypatch, X)
    store.statements.clear()
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="my plan"), label=_label(*KEPT)
    )


async def test_a_kept_block_is_stored_beside_the_shared_one_in_one_transaction(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """x's kept write deletes no row under `n`: the transaction spares it
    (`Decided.spared`). A teammate's write of the shared block spares x's kept one."""
    await _beside(store, monkeypatch)
    assert "DELETE" not in _shapes(store)
    assert sorted(store.rows) == sorted([KEY, SHADOW_KEY])
    assert store.rows[SHADOW_KEY]["content"] == "my plan"
    assert await _content(monkeypatch, X) == "my plan"
    assert await _content(monkeypatch, "y@example.com") == "the team's plan"

    store.statements.clear()
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="the team's new plan"), label=_label()
    )
    assert "DELETE" not in _shapes(store) and sorted(store.rows) == sorted([KEY, SHADOW_KEY])
    assert await _content(monkeypatch, X) == "the team's new plan"


async def test_a_kept_block_alone_drops_the_placeholder_under_the_namespace(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, X)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="my plan"), label=_label(*KEPT)
    )
    assert list(store.rows) == [SHADOW_KEY]


async def test_a_delete_spares_the_block_on_the_other_side(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """x, served their kept block, deletes it alone, and reads the shared one again; a
    teammate deletes the shared block alone, and x reads their kept one."""
    await _beside(store, monkeypatch)
    assert (await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))).deleted
    assert list(store.rows) == [KEY]
    assert await _content(monkeypatch, X) == "the team's plan"

    store.rows.clear()
    await _beside(store, monkeypatch)
    _as(monkeypatch, "y@example.com")
    assert (await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))).deleted
    assert list(store.rows) == [SHADOW_KEY]
    assert await _content(monkeypatch, X) == "my plan"
    assert await _content(monkeypatch, "y@example.com") is None


async def test_a_delete_left_only_a_kept_block_it_is_not_served_removes_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teammate's delete finds x's kept block alone: it removes none, and its placeholder
    under `n` rolls back with the transaction. x's own delete then removes the block."""
    _as(monkeypatch, X)
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="my plan"), label=_label(*KEPT)
    )
    _as(monkeypatch, "y@example.com")
    out = await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))
    assert out.deleted is False and list(store.rows) == [SHADOW_KEY]
    _as(monkeypatch, X)
    assert (await wm.handle_working_memory_delete(_input(WorkingMemoryDeleteInput))).deleted
    assert store.rows == {}


async def test_a_write_landing_on_another_persons_kept_block_is_refused(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _beside(store, monkeypatch)
    before = {k: dict(v) for k, v in store.rows.items()}
    _as(monkeypatch, "y@example.com")
    with pytest.raises(ValidationError) as raised:
        await wm.handle_working_memory_set(
            _input(WorkingMemorySetInput, content="ours"), label=_label("r1#0")
        )
    # y does not read x's kept block: the refusal names nothing of it.
    assert raised.value.extra == {"reason": "row_key_held"}
    assert store.rows == before


async def test_the_transaction_judges_an_unknown_set_by_its_rows_entries(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a shadow the loader read short, x's kept set is unknown to the scope: the
    transaction, where no statement runs, reads it from the row's own entries and spares
    the kept block."""
    from server.core.per_item_scope import Rows

    await _beside(store, monkeypatch)

    async def capped(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, capped=frozenset({"n~derived"}))

    monkeypatch.setattr(label_scope, "_loader", capped)
    monkeypatch.setattr(labels, "_reader", lambda: ("y@example.com", Rows.ADMITTED))
    await wm.handle_working_memory_set(
        _input(WorkingMemorySetInput, content="the team's new plan"), label=_label()
    )
    assert sorted(store.rows) == sorted([KEY, SHADOW_KEY])
    assert store.rows[SHADOW_KEY]["content"] == "my plan"
