"""`keys_held`: which memory keys a namespace holds a live row at now; `keys_read`: which
keys a search hit names the request is served."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.memory.app import key_holders
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS = "o", "ns"
# When a deleted row was deleted: any time, since only whether it is set is read.
_GONE = datetime(2026, 1, 1, tzinfo=UTC)


def _row(key: str, *, deleted: bool = False) -> dict[str, Any]:
    return {"memory_key": key, "tombstoned_at": _GONE if deleted else None}


def test_a_key_with_only_deleted_rows_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key counts while any row at it is not deleted: one whose rows are all deleted,
    and one the namespace never held, are not held. No key, no read."""
    asked: list[tuple[str, str, list[str]]] = []

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        asked.append((org, namespace, list(keys)))
        return [
            _row("live"),
            # The namespace's own row is deleted and another identity's is live.
            _row("mixed", deleted=True),
            _row("mixed"),
            _row("deleted", deleted=True),
            _row("deleted", deleted=True),
        ]

    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    keys = ["mixed", "deleted", "live", "never-held", "live", ""]
    assert asyncio.run(key_holders.keys_held(ORG, NS, keys)) == {"live", "mixed"}
    assert asked == [(ORG, NS, ["deleted", "live", "mixed", "never-held"])]
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["", ""])) == set()
    assert len(asked) == 1


@pytest.mark.parametrize("postgres", [False, True])
def test_the_store_reads_sequentially_only_under_clickhouse(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Under the Postgres authority every caller reads inside the barrier, which decides
    whether the read is sequential; under ClickHouse the statement asks for it itself."""
    from server.core import pg

    sent: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(sql)
            return []

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    asyncio.run(memory_repo.rows_at_keys(ORG, NS, ["k"], label=LabelScope(targets=(NS,)), ch=_CH()))
    (sql,) = sent
    assert ("select_sequential_consistency" in sql) is not postgres


@pytest.mark.parametrize(
    ("label", "per_key"),
    [
        (LabelScope(targets=(NS,)), 2),
        # A request's scope: the target, and its shadow where the request reads a set there.
        (LabelScope(targets=(NS,), shadows={shadow_of(NS): (7,)}), 3),
        (LabelScope(targets=(NS, shadow_of(NS))), 3),
    ],
)
def test_the_store_reads_an_own_row_per_name_and_one_more(label: LabelScope, per_key: int) -> None:
    """Fails when a read of a namespace and its shadow keeps two rows a key: the own rows
    under both names would fill them and cut the live row of another identity that holds
    the key."""
    sent: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            sent.append(sql)
            return []

    asyncio.run(memory_repo.rows_at_keys(ORG, NS, ["k"], label=label, ch=_CH()))
    (sql,) = sent
    assert f"LIMIT {per_key} BY memory_key" in sql


def _memory(
    key: str, agent: str, *, deleted: bool = False, namespace: str = NS, label_set_id: int = 0
) -> str:
    """One version of `key` under `agent`, deleted or live."""
    gone = "now64(3)" if deleted else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " value, version, tombstoned_at, label_set_id) VALUES"
        f" ('{ORG}', '{namespace}', '{agent}', '-', '-', '{key}', 'v', 1, {gone}, {label_set_id})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_live_row_of_any_identity_holds_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run against the table: the store's rows a key are enough to tell a key some
    identity still holds from one whose every row is deleted, in the namespace asked."""
    local = LocalCH(
        ddl("memory"),
        _memory("own-deleted-other-live", "-", deleted=True),
        _memory("own-deleted-other-live", "a", deleted=True),
        _memory("own-deleted-other-live", "b"),
        _memory("all-deleted", "-", deleted=True),
        _memory("all-deleted", "a", deleted=True),
        _memory("elsewhere", "-", namespace="other"),
        _memory("live", "a"),
    )
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: local)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    keys = ["own-deleted-other-live", "all-deleted", "elsewhere", "live"]
    assert asyncio.run(key_holders.keys_held(ORG, NS, keys)) == {"own-deleted-other-live", "live"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_another_identity_holds_a_key_whose_own_versions_under_both_names_are_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run against the table, for a request that reads a label set of the namespace's
    shadow. Fails when the own versions under the namespace and its shadow, both deleted,
    fill the rows read for the key and cut the live row of another identity."""
    shadow = shadow_of(NS)
    local = LocalCH(
        ddl("memory"),
        _memory("k", "-", deleted=True),
        _memory("k", "-", deleted=True, namespace=shadow, label_set_id=7),
        _memory("k", "b"),
    )

    async def scope(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=(NS,), shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: local)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: local)
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["k"])) == {"k"}


def test_the_holder_read_waits_for_published_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read runs inside `published_reads` of the namespace under the request's label
    scope, so under the Postgres authority it starts once ClickHouse holds what the
    namespace committed that the caller reads; a wait that fails fails the answer and reads
    nothing."""
    trail: list[Any] = []
    behind = False
    label = LabelScope(targets=(NS,), unheld={NS: ("src#1:everyone",)})

    async def scope(org: str, targets: Any) -> LabelScope:
        return label

    @asynccontextmanager
    async def published(org: str, namespaces: Any, *args: Any, **kw: Any) -> AsyncIterator[None]:
        # No `skip`: the wait is not allowed to pass with what ClickHouse holds.
        trail.append(("wait", org, list(namespaces), args, kw))
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        yield
        trail.append("left")

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        trail.append("read")
        return [_row("k")]

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    assert asyncio.run(key_holders.keys_held(ORG, NS, ["k"])) == {"k"}
    assert trail == [("wait", ORG, [NS], (), {"scope": label}), "read", "left"]
    behind = True
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.keys_held(ORG, NS, ["k"]))
    assert trail.count("read") == 1


def test_the_served_keys_are_judged_after_published_reads_of_the_namespace_and_its_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `keys_read` judges keys before ClickHouse holds what the namespace and
    its derived shadow committed that the request's label scope admits, under the Postgres
    authority, where a key is judged by a row that a write the request reads replaced, or
    serves a key once the wait fails. A write the scope leaves out is not waited for: the
    key is judged as ClickHouse held it before that write. A key no row holds is not
    served."""
    trail: list[Any] = []
    behind = False
    label = LabelScope(targets=(NS,), unheld={NS: ("src#1:everyone",)})

    async def scope(org: str, targets: Any) -> LabelScope:
        return label

    @asynccontextmanager
    async def published(org: str, namespaces: Any, *args: Any, **kw: Any) -> AsyncIterator[None]:
        trail.append(("wait", org, list(namespaces), args, kw))
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        yield
        trail.append("left")

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        trail.append(("read", sorted(keys)))
        return memory_repo.HiddenKeys(set(), {"k"}, {"k": [{"memory_key": "k"}]})

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    assert asyncio.run(key_holders.keys_read(ORG, NS, ["k", "gone", ""])) == {"k"}
    waited = ("wait", ORG, [NS, shadow_of(NS)], (), {"scope": label})
    assert trail == [waited, ("read", ["gone", "k"]), "left"]
    behind = True
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.keys_read(ORG, NS, ["k"]))
    assert len([t for t in trail if t[0] == "read"]) == 1


def test_a_runs_wait_follows_the_scope_it_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `run_keys_served` waits for Postgres under no label scope, or under
    another than the one it loaded of the namespace: a revision the caller does not read
    would hold the run's reads, or refuse them while ClickHouse lags."""
    loaded = LabelScope(targets=(NS,))
    waits: list[tuple[list[str], Any]] = []

    @asynccontextmanager
    async def published(org: str, namespaces: Any, **kw: Any) -> AsyncIterator[None]:
        waits.append((list(namespaces), kw.get("scope")))
        yield

    async def run_trace_keys(*_: Any, **__: Any) -> list[str]:
        return []

    async def judge(keys: set[str]) -> set[str]:
        return set()

    loads: list[list[str]] = []

    async def scope(org: str, targets: Any) -> LabelScope:
        loads.append(list(targets))
        return loaded

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(pg_validation, "published_reads", published)
    monkeypatch.setattr(memory_repo, "run_trace_keys", run_trace_keys)
    run = key_holders.run_keys_served(ORG, NS, "r1", 5, judge=judge)
    assert asyncio.run(run) == ([], set())
    ((names, waited_under),) = waits
    assert names == [NS, shadow_of(NS)] and waited_under is loaded and loads == [[NS]]


def _admitted(monkeypatch: pytest.MonkeyPatch, *, behind: bool = False) -> list[list[str]]:
    """The Postgres barrier (`pg_validation.admit`) counts one statement, as the client
    counts each statement's summary, and answers that the reads need not go sequentially,
    or refuses as ClickHouse being behind; each call's namespaces are kept."""
    from server.core import request_work

    calls: list[list[str]] = []

    async def admit(org: str, namespaces: Any, *_: Any, **__: Any) -> bool:
        calls.append(list(namespaces))
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 10, "elapsed_ns": 1000})
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    return calls


def _cold_scope(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The label scope's first load in the request reads a cold cache: one statement on
    the request; later loads of the same targets read none. Each load's targets are
    kept."""
    from server.core import request_work

    loads: list[Any] = []

    async def load(org: str, targets: Any) -> LabelScope:
        if targets not in loads:
            request_work.note_ch_summary({"read_rows": 10, "read_bytes": 100, "elapsed_ns": 1000})
        loads.append(targets)
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    return loads


def _on_request(work: Any) -> tuple[tuple[int, int, int], Any]:
    """The statements, rows and bytes `work` counts on its request, and its answer."""
    from server.core import request_work

    bag = request_work.begin()
    try:
        answer = asyncio.run(work)
    finally:
        request_work._current.set(None)
    return (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes), answer


def test_a_judgment_of_no_key_reads_the_scope_on_the_request_and_waits_for_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `keys_read` given no key skips the label scope or the wait for Postgres:
    a request whose list of keys is empty would then cost less on a cold cache, and pass
    while ClickHouse lags, where one whose keys are all hidden costs the scope and is
    refused, which tells of the hidden keys. The scope counts on the request; the wait is
    private work."""
    loads = _cold_scope(monkeypatch)
    admitted = _admitted(monkeypatch)
    counts, served = _on_request(key_holders.keys_read(ORG, NS, ["", ""]))
    assert served == set()
    assert counts == (1, 10, 100)
    assert loads == [(NS,)] and admitted == [[NS, shadow_of(NS)]]
    _admitted(monkeypatch, behind=True)
    with pytest.raises(ProjectionBehindError):
        asyncio.run(key_holders.keys_read(ORG, NS, []))


def test_a_judgment_with_per_item_keys_waits_for_postgres_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the per-item decision check (`live_only`, `keys_held`) takes its own
    barrier beside the judgment's: under the Postgres authority each judgment would send
    two barrier statements and could wait twice. The check reads inside the judgment's wait
    for the namespace and its shadow."""
    admitted = _admitted(monkeypatch)
    held: list[list[str]] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        read = {k: [{"memory_key": k}] for k in keys}
        return memory_repo.HiddenKeys(set(), set(keys), read)

    async def rows_at_keys(org: str, namespace: str, keys: Any, **_: Any) -> list[dict[str, Any]]:
        held.append(list(keys))
        return [_row("item-held")]

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "rows_at_keys", rows_at_keys)
    asked = ["k", "item-held", "item-gone"]
    served = asyncio.run(
        key_holders.keys_read(ORG, NS, asked, live_only=["item-held", "item-gone", "other"])
    )
    assert served == {"k", "item-held"}
    assert held == [["item-gone", "item-held"]]
    assert admitted == [[NS, shadow_of(NS)]]


def test_the_judgments_reads_name_the_op_and_keep_their_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the judgment's reads, private work, send an empty `log_comment` or drop
    the records they log: an operator could then neither group their statements under the
    op in `system.query_log` nor read a barrier's warning. A record logged inside reaches
    the handlers once the work ends; the request id stays off the comment."""
    import logging

    from server.core import ch

    comments: list[str] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        comments.append(ch.query_settings()["log_comment"])
        logging.getLogger("server.memory.store.reads").warning("judged inside")
        assert not [r for r in caplog.records if r.getMessage() == "judged inside"]
        return memory_repo.HiddenKeys(set(), set(keys), {k: [{"memory_key": k}] for k in keys})

    async def judged() -> set[str]:
        with ch.query_tag("run.get req-123"):
            return await key_holders.keys_read(ORG, NS, ["k"])

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(judged()) == {"k"}
    assert comments == ["run.get"]
    assert [r.getMessage() for r in caplog.records].count("judged inside") == 1


def test_every_trace_page_is_read_and_judged_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the first trace page's read counts on the request, as the bytes it reads
    include those of keys hidden from it, or when a run whose trace lists no key skips the
    scope or the wait for Postgres, which one whose keys are all hidden takes. Only the
    scope counts on the request, the same for both."""
    from server.core import ch, diagnostics, request_work

    pages: list[tuple[bool, str]] = []

    def trace(listed: list[str]) -> None:
        async def run_trace_keys(*_: Any, **__: Any) -> list[str]:
            pages.append((diagnostics.codes_only(), ch.query_settings()["log_comment"]))
            request_work.note_ch_summary({"read_rows": 5, "read_bytes": 50, "elapsed_ns": 1000})
            return listed

        monkeypatch.setattr(memory_repo, "run_trace_keys", run_trace_keys)

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        return memory_repo.HiddenKeys(set(keys), set(keys), {})

    async def served(run_id: str) -> Any:
        with ch.query_tag("run.get req-123"):
            return await key_holders.run_keys_served(ORG, NS, run_id, 5)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    counts = []
    for listed in ([], ["secret"]):
        _cold_scope(monkeypatch)
        admitted = _admitted(monkeypatch)
        trace(listed)
        spent, answer = _on_request(served("r1"))
        assert answer == ([], set())
        assert admitted == [[NS, shadow_of(NS)]]
        counts.append(spent)
    assert counts[0] == counts[1] == (1, 10, 100)
    assert pages == [(True, "run.get")] * 2


def test_a_runs_pages_wait_for_postgres_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when each trace page's judgment takes its own wait for Postgres: a page past
    the first is read only because keys left out made the cut short, so a wait that fails
    there, or the second barrier statement, would tell of them. The run waits once, before
    its first page, for the namespace and its shadow."""
    admitted = _admitted(monkeypatch)
    monkeypatch.setattr(key_holders, "TRACE_KEYS_PAGE", 1)

    async def run_trace_keys(org: str, ns: str, run_id: str, after: str, limit: int, **_: Any):
        return [k for k in ["a-hidden", "b-served"] if k > after][:limit]

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> memory_repo.HiddenKeys:
        read = {k: [{"memory_key": k}] for k in keys if k != "a-hidden"}
        return memory_repo.HiddenKeys({"a-hidden"} & set(keys), set(keys), read)

    monkeypatch.setattr(memory_repo, "run_trace_keys", run_trace_keys)
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    served = asyncio.run(key_holders.run_keys_served(ORG, NS, "r1", 1))
    assert served == (["b-served"], set())
    assert admitted == [[NS, shadow_of(NS)]]
