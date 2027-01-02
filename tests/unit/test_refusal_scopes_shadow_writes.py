"""A refusal recorded for a namespace binds both names its keys are held under.

A labelled row is stored in the target's derived shadow: `n` and `n~derived` hold one
namespace's keys (`naming.key_names`). A write's refused-value check reads the deletions
and erasures recorded under both names, whichever one its row is stored in, so a text a
deletion or an erasure recorded for `n` is refused when a label stores it in `n~derived`,
and one recorded for `n~derived` when it is written into `n`. Every path that checks a row
reaches it through the shared check (memory.set, memory.bulk_set, a capture's turns and
facts, a decision move), under ClickHouse and under Postgres. A write holds a refusal
stripe (ClickHouse) or tries the refusal lock (Postgres) of both names, so a forget or an
erasure page under either waits for it or refuses it. A write refused under the other name
answers as one refused under its own: the text a deleted labelled row held answers as a
deleted row's would, and costs the same statements.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import naming, request_work
from server.core.errors import ValidationError
from server.memory.api.models_bulk import MemoryBulkSetInput, MemorySetFromMessagesInput
from server.memory.api.models_bulk import _BulkSetEntry as BulkEntry
from server.memory.api.models_crud import MemorySetInput
from server.memory.domain.labels import LabelSet
from server.memory.store import refusals
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.test_extraction_refused_facts import DeletedValues
from tests.unit.test_memory_refusals import _Policy

N = "n"
SHADOW = naming.shadow_of(N)
DELETED = "The retired phrase is copper lark"
SAID = f"The user said: {DELETED}."
KEPT = "Deploys happen on Thursday"
LABELLED = LabelSet(("r1#0",), (), "bot", "agent")
# Each pair of the name a refusal is recorded under and the name a write is stored under.
ACROSS = [(N, SHADOW), (SHADOW, N)]
ACROSS_IDS = ["target to shadow", "shadow to target"]


def _row(namespace: str, text: str, user: str = "u") -> dict[str, Any]:
    """The policy row of a write of `text` by `user`, stored under `namespace`."""
    identity = {
        "org": "o",
        "namespace": namespace,
        "agent": "a",
        "user_id": user,
        "session_id": "s",
        "memory_key": "k",
    }
    return refusals.content_policy_row(identity, text)


def _answer(e: ValidationError) -> tuple[Any, ...]:
    return type(e), e.status_code, e.code, str(e), e.extra


# ---- the check, on the production table definitions ----------------------------------

# Each refusal a deletion or an erasure records under a name, as `record_clickhouse` is
# asked for it: a point deletion of the writer's row (`identity`), an erasure of the
# namespace, and an erasure of another user that captured the writer's row
# (`erased_identity`).
_RECORDED: dict[str, dict[str, Any]] = {
    "point deletion": {},
    "namespace erasure": {"scope_kind": "namespace"},
    "user erasure": {"scope_kind": "user_id", "scope_value": "erased"},
}


def _scope(kind: str, name: str) -> dict[str, Any]:
    scope = dict(_RECORDED[kind])
    if scope.get("scope_kind") == "namespace":
        scope["scope_value"] = name
    return scope


@pytest.fixture
def kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    monkeypatch.setattr(refusals, "_writer", lambda: "process:test")
    return KeptCH(tmp_path, ddl("memory_refusals"), ddl("erasure_requests"))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(("recorded", "written"), ACROSS, ids=ACROSS_IDS)
@pytest.mark.parametrize("kind", list(_RECORDED))
async def test_a_refusal_recorded_under_one_name_refuses_a_write_stored_under_the_other(
    kept: KeptCH, recorded: str, written: str, kind: str
) -> None:
    """Fails when the check reads the policy of the name the row is stored in alone: a
    text deleted or erased in `n` would be stored again in `n~derived` for its label's
    readers, and one deleted in `n~derived` stored again in `n` for every reader. A write
    into another namespace is not refused."""
    await refusals.record_clickhouse(kept, [_row(recorded, DELETED)], **_scope(kind, recorded))
    with pytest.raises(ValidationError, match="refused by a previous deletion"):
        await refusals.check_clickhouse(kept, [_row(written, SAID)])
    await refusals.check_clickhouse(kept, [_row("other", SAID)])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_rows_named_refused_include_a_row_stored_under_the_other_name(
    kept: KeptCH,
) -> None:
    """`refused_rows`, which an import, an extraction and a proposal read to skip a deleted
    text and write the rest, names a shadow row whose text was deleted in the target, and
    leaves the target's row of another text and the same text in another namespace."""
    await refusals.record_clickhouse(kept, [_row(N, DELETED)])
    rows = [_row(SHADOW, SAID), _row(N, KEPT), _row("other", SAID)]
    assert await refusals.refused_rows(kept, rows) == [0]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_unfinished_erasure_holds_back_a_write_and_not_a_read_of_the_refused(
    kept: KeptCH,
) -> None:
    """A caller that writes the rest waits for an erasure that may reach the rows; one that
    writes none (`wait=False`, `refused_heads`) is told which a deletion refuses."""
    await refusals.record_clickhouse(kept, [_row(N, DELETED)])
    erasure = {"org": _row(N, SAID)["org"], "scope_type": "user_id", "scope_value": "someone"}
    await kept.insert("loom.erasure_requests", [erasure | {"status": "in_progress"}])
    rows = [_row(N, SAID), _row(N, KEPT)]
    with pytest.raises(refusals.ErasureUnfinished):
        await refusals.refused_rows(kept, rows)
    assert await refusals.refused_rows(kept, rows, wait=False) == [0]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_text_a_deleted_labelled_row_held_answers_as_a_deleted_rows_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer of `n` who reads no labelled row writes a text deleted from one in
    `n~derived`: the refusal, and the statements the check sends, are those of a text
    deleted from a row of `n` itself, so neither tells the writer a hidden row held it."""
    monkeypatch.setattr(refusals, "_writer", lambda: "process:test")
    answers, sent = [], []
    for at, recorded in enumerate((N, SHADOW)):
        ch = KeptCH(tmp_path / str(at), ddl("memory_refusals"), ddl("erasure_requests"))
        await refusals.record_clickhouse(ch, [_row(recorded, DELETED)])
        statements: list[str] = []
        query_all = ch.query_all

        async def recorded_read(
            sql: str, params: Any = None, *, _all: Any = query_all, _sent: Any = statements
        ) -> Any:
            _sent.append(sql)
            return await _all(sql, params)

        ch.query_all = recorded_read  # type: ignore[method-assign]
        with pytest.raises(ValidationError) as refused:
            await refusals.check_clickhouse(ch, [_row(N, SAID)])
        answers.append(_answer(refused.value))
        sent.append(statements)
    assert answers[0] == answers[1]
    assert answers[0][1:] == (
        422,
        "VALIDATION_FAILED",
        str(refusals._refused()),
        {"reason": "forgotten"},
    )
    assert sent[0] == sent[1]


# ---- the fences and locks a write and a forget take -----------------------------------


def _scopes(groups: Any) -> set[str]:
    return {group.gate for group in groups}


@pytest.mark.parametrize("stored", [N, SHADOW])
def test_a_write_holds_a_refusal_stripe_of_both_names(stored: str) -> None:
    """Under ClickHouse a write's refusal fence holds a stripe of the namespace scope of
    both names its key is held under, so an erasure's capture of either drains it."""
    held = _scopes(refusals.fence_slots([_row(stored, KEPT)]))
    for name in (N, SHADOW):
        assert refusals._gate(refusals._scope("namespace", "o", name)) in held


@pytest.mark.parametrize(("forgotten", "written"), ACROSS, ids=ACROSS_IDS)
def test_a_forget_under_either_name_excludes_a_write_under_the_other(
    forgotten: str, written: str
) -> None:
    """A forget of a row with no user takes the gate of its namespace scope; a write of
    the other name holds a stripe of that scope, so the forget waits for it and the write
    that comes after reads the forget's refusal."""
    forget = refusals.forget_fence([_row(forgotten, DELETED, user="-")])
    write = refusals.fence_slots([_row(written, KEPT, user="-")])
    assert set(forget.gates) & _scopes(write)


class _Locks:
    """A Postgres connection that records the names each try of the shared refusal locks
    binds, and grants them."""

    def __init__(self) -> None:
        self.tried: list[list[str]] = []

    async def fetchval(self, sql: str, names: list[str]) -> bool:
        assert sql == refusals._TRY_SHARED
        self.tried.append(names)
        return True

    async def execute(self, sql: str, *args: Any) -> None:
        return None


@pytest.mark.parametrize("stored", [N, SHADOW])
async def test_a_postgres_write_tries_the_refusal_lock_of_both_names(stored: str) -> None:
    """Parity with the ClickHouse stripes: a write tries the namespace lock of both names
    its key is held under, so an erasure page that holds either refuses it at once."""
    conn = _Locks()
    await refusals.lock_postgres(conn, [_row(stored, KEPT)])
    (tried,) = conn.tried
    for name in (N, SHADOW):
        assert refusals._scope("namespace", "o", name) in tried


class _Advisory:
    """One Postgres server's advisory locks as two connections see them: a lock taken
    exclusively (`pg_advisory_xact_lock`) fails every try of it shared."""

    def __init__(self) -> None:
        self.exclusive: set[str] = set()

    def connection(self) -> Any:
        locks = self

        class _Conn:
            async def execute(self, sql: str, *args: Any) -> None:
                if "pg_advisory_xact_lock(" in sql:
                    locks.exclusive.add(args[0])

            async def fetchval(self, sql: str, names: list[str]) -> bool:
                assert sql == refusals._TRY_SHARED
                return not locks.exclusive & set(names)

        return _Conn()


@pytest.mark.parametrize(("cut", "written"), ACROSS, ids=ACROSS_IDS)
async def test_a_user_erasure_page_holding_one_name_refuses_a_write_under_the_other(
    cut: str, written: str
) -> None:
    """A user erasure page whose cut holds one name of a key refuses a write of another
    user stored under the other name, as the page's refusals bind it: the write's try of
    that name's namespace lock fails, before it sends anything. A write of a namespace
    the page does not hold is admitted meanwhile."""
    locks = _Advisory()
    page = locks.connection()
    await refusals.lock_erasure(page, "o", "erased")
    await refusals.lock_namespaces(page, "o", [cut])
    await refusals.lock_postgres(locks.connection(), [_row("other", KEPT, user="u")])
    with pytest.raises(refusals.RefusalLocked):
        await refusals.lock_postgres(locks.connection(), [_row(written, KEPT, user="u")])


# ---- the Postgres check ------------------------------------------------------------------


class _HeldUnder(_Policy):
    """`loom.memory_refusals` holding `values` under the name `name` alone, as either store
    answers it: a statement answers them only when the names it binds (`$2` on Postgres,
    `names` on ClickHouse) include `name`."""

    def __init__(self, name: str, *values: Any) -> None:
        super().__init__(*values)
        self.name = name
        self.bound: list[list[str]] = []

    async def fetch(self, sql: str, *args: Any) -> Any:
        names = args[1]
        assert isinstance(names, list), "a policy statement binds the names as $2"
        self.bound.append(names)
        if self.name not in names:
            return []
        return await super().fetch(sql, *args)

    async def query_all(self, sql: str, params: Any = None) -> Any:
        names = list(params["names"])
        self.bound.append(names)
        if self.name not in names:
            return []
        return await super().query_all(sql, params)


@pytest.mark.parametrize(("recorded", "written"), ACROSS, ids=ACROSS_IDS)
async def test_the_postgres_check_reads_the_refusals_of_both_names(
    recorded: str, written: str
) -> None:
    """Fails when the policy read and the probe bind the stored name alone."""
    conn = _HeldUnder(recorded, DELETED)
    with pytest.raises(ValidationError, match="refused by a previous deletion"):
        await refusals.check_postgres(conn, [_row(written, SAID)])
    assert conn.bound and all(names == naming.key_names(N) for names in conn.bound)


@pytest.mark.parametrize("recorded", [N, SHADOW])
async def test_a_batch_of_both_names_reads_the_refusals_of_both(
    monkeypatch: pytest.MonkeyPatch, recorded: str
) -> None:
    """A read whose keys lie under both names of one namespace, a page of the past or a
    search at a time, matches them in one batch on either store. Fails when the batch
    takes the two names for two namespaces and refuses to read them together, or reads
    the refusals of one name alone."""
    probes = [
        refusals.read_probe(("o", N, "u"), [SAID], erasure_only=False),
        refusals.read_probe(("o", SHADOW, "u"), [SAID], erasure_only=False),
        refusals.read_probe(("o", SHADOW, "u"), [KEPT], erasure_only=False),
    ]
    conn = _HeldUnder(recorded, DELETED)
    assert await refusals._matched_many_postgres(conn, probes) == [True, True, False]
    ch = _HeldUnder(recorded, DELETED)
    monkeypatch.setattr(refusals.pg, "enabled", lambda: False)
    sizes = await refusals._read_sizes(ch, probes)
    matched = await refusals.refused_sized(ch, list(zip(probes, sizes, strict=True)))
    assert matched == [True, True, False]
    for store in (conn, ch):
        assert store.bound and all(names == naming.key_names(N) for names in store.bound)


@pytest.mark.parametrize("native", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize(("recorded", "written"), ACROSS, ids=ACROSS_IDS)
async def test_a_restore_marks_a_text_deleted_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch, native: bool, recorded: str, written: str
) -> None:
    """The restore marks of a listing (`refused_whole_texts`) hold a whole text deleted
    under the other name of its key as refused, as `memory.restore`'s write would."""
    store = _HeldUnder(recorded, DELETED)

    @asynccontextmanager
    async def connection() -> AsyncIterator[_HeldUnder]:
        yield store

    monkeypatch.setattr(refusals.pg, "enabled", lambda: native)
    monkeypatch.setattr(refusals.pg, "connection", connection)
    texts = [("u", DELETED), ("u", KEPT)]
    assert await refusals.refused_whole_texts(store, "o", written, texts) == [True, False]
    assert store.bound and all(names == naming.key_names(N) for names in store.bound)


@pytest.mark.parametrize("native", [False, True], ids=["clickhouse", "postgres"])
@pytest.mark.parametrize(("recorded", "written"), ACROSS, ids=ACROSS_IDS)
async def test_the_refused_values_of_a_key_include_a_text_deleted_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch, native: bool, recorded: str, written: str
) -> None:
    """`refused_values`, which a change request and a read of one key's values ask, finds
    a text deleted under the other name of the key as refused, and a kept text not.
    Fails when it reads the refusals of the key's stored name alone."""
    store = _HeldUnder(recorded, DELETED)

    @asynccontextmanager
    async def connection() -> AsyncIterator[_HeldUnder]:
        yield store

    monkeypatch.setattr(refusals.pg, "enabled", lambda: native)
    monkeypatch.setattr(refusals.pg, "connection", connection)
    key = ("o", written, "u")
    assert await refusals.refused_values(store, key, [SAID], erasure_only=False)
    assert not await refusals.refused_values(store, key, [KEPT], erasure_only=False)
    assert store.bound and all(names == naming.key_names(N) for names in store.bound)


class _Metered(_HeldUnder):
    """`_HeldUnder` that meters each statement as the store clients do: a ClickHouse
    statement is sent with `statement_settings`' log comment and folds its summary into
    the bound request's work (`note_ch_summary`), a Postgres one is counted there
    (`note_pg_statement`). Keeps each ClickHouse statement's log comment."""

    def __init__(self, name: str, *values: Any) -> None:
        super().__init__(name, *values)
        self.comments: list[str] = []
        self.sent_pg = 0

    async def fetch(self, sql: str, *args: Any) -> Any:
        self.sent_pg += 1
        request_work.note_pg_statement(1.0)
        return await super().fetch(sql, *args)

    async def query_all(self, sql: str, params: Any = None) -> Any:
        self.comments.append(str(ch_module.statement_settings(sql).get("log_comment") or ""))
        request_work.note_ch_summary({"read_rows": 4, "read_bytes": 512, "elapsed_ns": 10**6})
        return await super().query_all(sql, params)


async def _each_read(store: _Metered, native: bool) -> None:
    """Every read of the policy a write or a read of the past sends, on one store: the
    write's check of a text the shadow refuses and of one it does not, the batched match
    of a page, a listing's restore marks and a read of one key's values."""
    check = refusals.check_postgres if native else refusals.check_clickhouse
    with pytest.raises(ValidationError):
        await check(store, [_row(N, SAID)])
    await check(store, [_row(N, KEPT)])
    probes = [refusals.read_probe(("o", N, "u"), [SAID, KEPT], erasure_only=False)]
    if native:
        await refusals.refused_values_many(probes)
    else:
        sizes = await refusals._read_sizes(store, probes)
        await refusals.refused_sized(store, list(zip(probes, sizes, strict=True)))
    await refusals.refused_whole_texts(store, "o", N, [("u", DELETED)])
    await refusals.refused_values(store, ("o", N, "u"), [SAID], erasure_only=False)


def _authority(monkeypatch: pytest.MonkeyPatch, store: Any, native: bool) -> None:
    """Serve the Postgres reads from `store` when `native`, else ClickHouse's. Taking the
    pooled connection notes its wait in the bound request's work, as the pool does."""

    @asynccontextmanager
    async def connection() -> AsyncIterator[Any]:
        request_work.note_pg_wait(1.0)
        yield store

    monkeypatch.setattr(refusals.pg, "enabled", lambda: native)
    monkeypatch.setattr(refusals.pg, "connection", connection)


@pytest.mark.parametrize("native", [False, True], ids=["clickhouse", "postgres"])
async def test_a_refusal_read_leaves_no_part_in_the_requests_counted_work(
    monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    """What a check reads, and how many statements follow its first, depend on the
    refusals the shadow holds, which a writer or a reader of `n` may not read. Fails when
    one of its statements is counted in the request's work (`Server-Timing`, its ledger
    row), where its rows read and their count would tell such a caller whether the shadow
    holds a refusal, when the wait for its pooled Postgres connection is, or when it is
    sent without its op or with the request id in `system.query_log`."""
    store = _Metered(SHADOW, DELETED)
    _authority(monkeypatch, store, native)
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}),
        request_work.bind(bag),
        ch_module.query_tag("memory.set r-1"),
    ):
        await _each_read(store, native)
    assert (store.sent_pg > 0) is native and (bool(store.comments) is not native)
    assert bag.ch_statements == 0 and bag.ch_read_bytes == 0
    assert bag.pg_statements == 0 and bag.pg_wait_ms == 0
    assert set(store.comments) <= {"memory.set"}


@pytest.mark.parametrize("native", [False, True], ids=["clickhouse", "postgres"])
async def test_a_record_logged_inside_a_refusal_read_is_logged_once_it_returns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], native: bool
) -> None:
    """A statement's deadline or retry warning raised inside a refusal read is the
    operator's, as for any statement: fails when it is dropped, or logged twice."""
    from server.core import logging_config

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(logging_config, "_configured", False)
    logging_config.configure_logging()
    store = _HeldUnder(SHADOW, DELETED)
    query_all, fetch = store.query_all, store.fetch
    warned: list[str] = []

    def warn(store_name: str) -> None:
        # The first statement of the read passes its deadline.
        if not warned:
            warned.append(store_name)
            logging.getLogger(f"server.core.{store_name}").warning("statement passed its deadline")

    async def warned_query(sql: str, params: Any = None) -> Any:
        warn("ch")
        return await query_all(sql, params)

    async def warned_fetch(sql: str, *args: Any) -> Any:
        warn("pg")
        return await fetch(sql, *args)

    monkeypatch.setattr(store, "query_all", warned_query)
    monkeypatch.setattr(store, "fetch", warned_fetch)
    _authority(monkeypatch, store, native)
    with request_work.http_owner({}):
        assert not await refusals.refused_values(store, ("o", N, "u"), [KEPT], erasure_only=False)
    assert capsys.readouterr().out.count("statement passed its deadline") == 1


async def test_a_read_of_the_past_reads_its_refusal_sizes_uncounted() -> None:
    """The erasure ledger read a read of the past folds its probes' sizes into runs
    uncounted, as the rest of the probe does, and counted when it folds none in."""
    from server.memory.store import past_time as past_store

    sent: list[bool] = []

    class _Ledger:
        async def query_all(self, sql: str, params: Any = None) -> list[Any]:
            sent.append("memory_refusals" in sql)
            request_work.note_ch_summary({"read_rows": 4, "read_bytes": 512, "elapsed_ns": 1})
            return []

    probes = [refusals.read_probe(("o", N, "u"), [SAID], erasure_only=False)]
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag):
        await past_store.ledger_and_sizes("o", N, 0, 0, probes, ch=_Ledger())
        assert bag.ch_statements == 0
        await past_store.ledger_and_sizes("o", N, 0, 0, [], ch=_Ledger())
    assert sent == [True, False] and bag.ch_statements == 1


# ---- each write path that checks a row ---------------------------------------------------


class _DeletedUnder(DeletedValues):
    """ClickHouse's `loom.memory_refusals` holding `values` under the name `name` alone: a
    policy read answers them only when the names it binds include `name`. Keeps each row
    inserted, by table."""

    def __init__(self, name: str, *values: Any) -> None:
        super().__init__(*values)
        self.name = name
        self.inserts: dict[str, list[dict[str, Any]]] = {}

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        if "memory_refusals" in sql and self.name not in (params or {})["names"]:
            return []
        return await super().query_all(sql, params)

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.setdefault(table, []).extend(rows)


def _set_write(value: str, label: LabelSet | None) -> Any:
    """memory.set's write of `value` into `n`, its row built as the phase builds it: in the
    derived shadow for a label that names a namespace."""
    from server.memory.app.set_commit import _SetWrite
    from server.memory.app.write import _set_build_memory_row

    body = MemorySetInput(org="o", namespace=N, agent="a", memory_key="k", value=value)
    body._label = label
    w = _SetWrite(
        input=body,
        version=7,
        retyped_from="",
        existing=None,
        expires_at=None,
        serialized_value=json.dumps(value),
        label=label,
    )
    _set_build_memory_row(w)
    return w


@pytest.mark.parametrize(("recorded", "label"), [(N, LABELLED), (SHADOW, None)], ids=ACROSS_IDS)
async def test_memory_set_refuses_a_text_deleted_under_the_other_name(
    recorded: str, label: LabelSet | None
) -> None:
    """The commit's check (`set_commit._refuse_as_commit`, which a dry run runs as the
    commit does) of a labelled row stored in `n~derived` whose text was deleted in `n`,
    and of a row of `n` whose text was deleted in `n~derived`."""
    from server.memory.app import set_commit

    w = _set_write(SAID, label)
    assert w.memory_row["namespace"] == (SHADOW if label else N)
    with pytest.raises(ValidationError) as refused:
        await set_commit._refuse_as_commit(w, _DeletedUnder(recorded, DELETED))
    assert refused.value.extra == {"reason": "forgotten"}


@pytest.mark.parametrize(("recorded", "label"), [(N, LABELLED), (SHADOW, None)], ids=ACROSS_IDS)
async def test_memory_bulk_set_refuses_a_text_deleted_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch, recorded: str, label: LabelSet | None
) -> None:
    """A batch's rows, moved apart into `n~derived` when the append's reads attribute it
    (`bulk_set._append_apart`), are checked against `n`'s deletions, and a batch of `n`
    against `n~derived`'s, by the check its commit and its dry run run."""
    from server.memory.app import bulk_set, labels

    async def recorded_write(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(labels, "record_write", recorded_write)
    batch = MemoryBulkSetInput(
        org="o", namespace=N, agent="a", entries=[BulkEntry(memory_key="k", value=SAID)]
    )
    batch.entries[0]._label = label or LabelSet((), (), "bot", "agent")
    state = SimpleNamespace(memory_rows=[_set_write(SAID, None).memory_row])
    await bulk_set._append_apart(batch, state)
    assert state.memory_rows[0]["namespace"] == (SHADOW if label else N)
    with pytest.raises(ValidationError) as refused:
        await refusals.check_rows(_DeletedUnder(recorded, DELETED), state.memory_rows)
    assert refused.value.extra == {"reason": "forgotten"}


@pytest.mark.parametrize(("recorded", "stored"), ACROSS, ids=ACROSS_IDS)
async def test_a_captures_turns_are_refused_by_a_deletion_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch, recorded: str, stored: str
) -> None:
    """memory.set_from_messages stores a capture's turns in `n~derived` when its reads
    attribute its facts (`extract.handler._turns`), else in `n`: each turn is checked
    against the deletions of both names before it is stored, and none is stored."""
    from server.memory.app import evidence
    from server.memory.app.extract.evidence import _write_source_evidence

    ch = _DeletedUnder(recorded, DELETED)
    monkeypatch.setattr(evidence, "get_client", lambda: ch)
    sent = MemorySetFromMessagesInput(
        org="o", namespace=N, agent="a", messages=[{"role": "user", "content": SAID}]
    )
    turns = sent.model_copy(update={"namespace": stored})
    with pytest.raises(ValidationError) as refused:
        await _write_source_evidence(turns, [{"role": "user", "content": SAID}])
    assert refused.value.extra == {"reason": "forgotten"}
    assert ch.inserts == {}


@pytest.mark.deleted_value_check
@pytest.mark.parametrize("recorded", [N, SHADOW])
async def test_a_captures_facts_skip_a_text_deleted_under_either_name(recorded: str) -> None:
    """An extraction skips a fact whose text was deleted before it writes the rest
    (`pipeline.drop_deleted_values`, read under the target the call names), and stores a
    fact its reads attribute in `n~derived` (`bulk_labels.write_extracted`): the skip reads
    the deletions of both names, as the commit of either row does, so a text deleted from a
    labelled row is skipped rather than refusing the whole batch at its commit."""
    from server.memory.app import pipeline

    scope = {"org": "o", "namespace": N, "agent": "a", "user_id": "u", "session_id": "s"}
    entries = [BulkEntry(memory_key="k1", value=SAID), BulkEntry(memory_key="k2", value=KEPT)]
    kept, gone = await pipeline.drop_deleted_values(
        _DeletedUnder(recorded, DELETED), scope, entries
    )
    assert [e.memory_key for e in kept] == ["k2"]
    assert [(g.memory_key, g.verdict) for g in gone] == [("k1", "forgotten")]


async def test_a_decision_move_is_refused_by_a_deletion_in_the_shadow_of_its_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decision moved from a collection's mirror into the collection writes its chunks
    there through the checked insert (`decision_moves._copy_search`): a chunk whose text was
    deleted from a labelled row of the collection's shadow is refused, and nothing of it is
    stored."""
    from server.memory.app import decision_moves
    from server.memory.store import chunk_vector_index

    mirror = "acl-" + "0" * 24
    chunk = {
        "org": "o",
        "namespace": mirror,
        "agent": "extractor",
        "user_id": "-",
        "session_id": "-",
        "chunk_index": 0,
        "content_sha256": "0" * 64,
        "content": SAID,
        "caption": "",
        "source_url": "",
        "source_local_path": "",
        "parent_memory_key": "k",
        "tombstoned_at": None,
    }

    async def documents(*_a: Any) -> list[dict[str, Any]]:
        return []

    async def chunks(*_a: Any) -> list[dict[str, Any]]:
        return [chunk]

    async def targets(_rows: Any) -> dict[str, Any]:
        return {}

    async def index_rows(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a refused chunk sends no index copy")

    ch = _DeletedUnder(SHADOW, DELETED)
    monkeypatch.setattr(decision_moves, "get_client", lambda: ch)
    monkeypatch.setattr(decision_moves.store, "embedding_rows", documents)
    monkeypatch.setattr(decision_moves.store, "chunk_rows", chunks)
    monkeypatch.setattr(chunk_vector_index, "read_targets", targets)
    monkeypatch.setattr(chunk_vector_index, "write_index_rows", index_rows)
    with pytest.raises(ValidationError) as refused:
        await decision_moves._copy_search("o", "k", from_store=mirror, to_store=N, to_key="k")
    assert refused.value.extra == {"reason": "forgotten"}
    assert ch.inserts == {}
