"""memory.delete removes only the versions of a key its caller is served. A version stored
in the derived shadow under a label set the caller does not read stays live, and a key
whose only version is such a one answers as a key with none. Each case runs the same
delete in a world that holds the hidden version and in one that does not: the answers,
the statements sent, the governance records, the audit rows and the labels noted for the
call's audit rows are the same, and the answer's `Server-Timing` and ledger row name no
statement count or bytes read in either. The rows live in loom.memory on
clickhouse-local."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import server.memory.app.handlers as hm
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import governance_journal, label_scope, naming, request_work
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Rows
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryDeleteInput
from server.memory.app import labels
from server.memory.store.refusals import check_clickhouse as check_consent
from server.memory.store.rows import build_first_version_row
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec, view

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.usefixtures("no_blacklisted_values"),
]

ORG, NS, KEY = "o", "n", "plan"
SHADOW = naming.shadow_of(NS)
MEMORY_ID = "00000000-0000-0000-0000-00000000000a"
OTHER_ID = "00000000-0000-0000-0000-00000000000b"
WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
# The label sets of the shadow: the caller reads SEEN and KEPT, and not UNSEEN.
SEEN, UNSEEN, KEPT = 11, 22, 33
PERSON = "x@example.com"
_ENTRIES = {
    SEEN: ["r1#0"],
    UNSEEN: ["r2#0"],
    KEPT: ["r1#0", label_scope.kept_entry(PERSON)],
}
CALLER = AuthInfo(subject="user:u1", org=ORG, namespaces=("*",), roles=(), is_service_account=False)
_WRITTEN = datetime(2026, 1, 1)
_OLD, _NEW = 1_900_000_000_000_000_000, 1_900_000_005_000_000_000


class _LoggedCH(KeptCH):
    """A KeptCH that logs each statement and insert sent while `logging` is set."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.logging = False
        self.log: list[tuple[Any, ...]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        if self.logging:
            self.log.append(("query", sql, json.dumps(params, sort_keys=True, default=str)))
        return await super().query_all(sql, params, **kw)

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        if self.logging:
            self.log.append(("insert", table, len(rows)))
        await super().insert(table, rows, *a, **kw)

    async def execute(self, sql: str, *a: Any, **kw: Any) -> int:
        if self.logging and not sql.startswith("INSERT INTO "):
            self.log.append(("execute", sql))
        return await super().execute(sql, *a, **kw)


def _world(monkeypatch: pytest.MonkeyPatch, path: Path) -> _LoggedCH:
    """loom.memory and its history on clickhouse-local, behind every client the delete
    reads and writes through."""
    from server.core import ch as ch_mod

    path.mkdir()
    ch = _LoggedCH(
        path,
        ddl("memory"),
        ddl("memory_versions"),
        view("memory_versions_mv"),
        ddl_less_vector_codec("memory_embeddings"),
        ddl_less_vector_codec("memory_chunks"),
        ddl("procedure_runs"),
        ddl("publication_requests"),
        ddl("namespaces"),
    )
    monkeypatch.setattr(hm, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    for name in ("query_all", "query_one", "insert", "execute"):
        monkeypatch.setattr(ch_mod.get_client(), name, getattr(ch, name))
    return ch


@pytest.fixture(autouse=True)
def _wired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.memory.store.refusals.check_clickhouse", check_consent)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        # The caller's scope of the target reads the SEEN and KEPT sets of its shadow, and
        # knows every set the shadow holds, as a loader that read the shadow whole does.
        shadows = {naming.shadow_of(t): (SEEN, KEPT) for t in targets or ()}
        return LabelScope(
            targets=targets,
            shadows=shadows,
            loaded={s: frozenset({SEEN, UNSEEN, KEPT}) for s in shadows},
            kept={s: frozenset({KEPT}) for s in shadows},
        )

    async def nothing_announced(*_a: Any, **_kw: Any) -> bool:
        return False

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(hm.webhooks, "announce", nothing_announced)


def _row(
    *,
    label: int,
    version: int,
    agent: str = "a",
    memory_id: str = MEMORY_ID,
    actor: str = "process:writer",
) -> dict[str, Any]:
    """A version of the key under the shadow, stored with label set `label`, or under the
    namespace itself with none (`label` 0), under `agent`."""
    value = f"steps of {label}"
    return build_first_version_row(
        {
            "org": ORG,
            "namespace": SHADOW if label else NS,
            **WHO,
            "agent": agent,
            "memory_id": memory_id,
            "memory_key": KEY,
            "memory_type": "procedural",  # not embedded: no vector to retire
            "value": json.dumps(value),
            "value_json": "{}",
            "content_sha256": sha256_value(value),
            "actor": actor,
            "source_class": "imported",
            "confidence": 1.0,
            "version": version,
            "label_set_id": label,
            "input_namespaces": _ENTRIES.get(label, []),
        },
        now=_WRITTEN,
    )


async def _as(caller: AuthInfo | None, call: Callable[[], Awaitable[Any]]) -> Any:
    """`call` in a request made with `caller`, in a task of its own so the request's auth
    stays out of the test's context."""

    async def bound() -> Any:
        set_current_auth(caller)
        return await call()

    return await asyncio.create_task(bound())


class _Run:
    """What one delete answered and left: the answer, the statements it sent, the
    governance records and audit rows it wrote, the request's work bag, and the key's live
    rows after it, by (namespace, agent)."""

    def __init__(self) -> None:
        self.out: Any = None
        self.log: list[tuple[Any, ...]] = []
        self.records: list[tuple[str, str, dict[str, Any]]] = []
        self.audit: list[dict[str, Any]] = []
        self.work = request_work.RequestWork()
        self.live: dict[tuple[str, str], int] = {}

    def answer(self) -> dict[str, Any]:
        """The answer less its version, a fresh stamp on every call."""
        return self.out.model_dump(exclude={"version"})

    def labels_noted(self) -> list[Any]:
        return sorted(json.dumps(v, sort_keys=True, default=str) for v in self.work.row_labels)


async def _deleted(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    rows: list[dict[str, Any]],
    *,
    agent: str = "a",
) -> _Run:
    """memory.delete of the key under `agent` by the caller, over a world of `rows`."""
    run = _Run()
    ch = _world(monkeypatch, path)
    if rows:
        await ch.insert("loom.memory", rows)

    async def record(changes: Any, **_kw: Any) -> list[str]:
        batch = [changes] if isinstance(changes, governance_journal.Change) else list(changes)
        run.records.extend((c.kind, c.namespace, c.body) for c in batch)
        return [c.record_id for c in batch]

    async def audited(event_type: str, **kw: Any) -> str:
        run.audit.append({"event_type": event_type, **kw})
        return "hash"

    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr("server.observability.audit.emit", audited)
    monkeypatch.setattr("server.observability.audit.emit_strict", audited)
    body = MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **{**WHO, "agent": agent})
    with request_work.bind(run.work):
        ch.logging = True
        run.out = await _as(CALLER, lambda: hm.handle_memory_delete(body))
        ch.logging = False
    run.log = ch.log
    found = await ch.query_all(
        "SELECT namespace, agent, version FROM loom.memory FINAL "
        "WHERE memory_key = {k:String} AND tombstoned_at IS NULL",
        {"k": KEY},
    )
    run.live = {(r["namespace"], r["agent"]): int(r["version"]) for r in found}
    return run


def _shapes(log: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """The statements of `log` without their parameters: a tombstone's version and time
    are drawn from the clock on each run."""
    return [entry[:2] if entry[0] == "query" else entry for entry in log]


@pytest.mark.parametrize("agent", ["a", "b"], ids=["its-identity", "another-agent"])
async def test_a_key_whose_only_version_is_hidden_is_left_and_answered_as_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str
) -> None:
    """Fails when a delete over a key whose only live version the caller is not served
    removes that version, under the identity it names or, through the read under every
    agent, under another agent of its user, or when anything it sends, records or notes
    differs from a delete of a key with no version. The version's writer did not ask for
    the removal, and the statements of the removal would tell the caller it was there."""
    runs = {}
    for world, rows in (("hidden", [_row(label=UNSEEN, version=_OLD, agent=agent)]), ("none", [])):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, rows)
    hidden, none = runs["hidden"], runs["none"]
    assert hidden.answer() == none.answer()
    assert hidden.out.tombstoned is False and hidden.out.found is False
    assert hidden.log == none.log
    assert hidden.records == none.records == []
    assert hidden.audit == none.audit
    assert hidden.labels_noted() == none.labels_noted()
    assert hidden.live == {(SHADOW, agent): _OLD}
    assert hidden.work.store_parts_withheld and none.work.store_parts_withheld


@pytest.mark.parametrize("newer", ["served", "hidden"])
async def test_a_delete_beside_a_hidden_version_leaves_it_and_sends_what_one_without_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, newer: str
) -> None:
    """Fails when a delete of the version the caller is served also tombstones the key's
    version under the other name that the caller is not served (a previous build's write
    beside a labelled one, or a supersession that failed), or sends, records or notes
    anything a delete of the same served version with no such version beside it does not.
    The hidden version may be the newer of the two or the older."""
    served_at, hidden_at = (_NEW, _OLD) if newer == "served" else (_OLD, _NEW)
    served = _row(label=0, version=served_at)
    beside = _row(label=UNSEEN, version=hidden_at)
    runs = {}
    for world, rows in (("hidden", [served, beside]), ("none", [served])):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, rows)
    hidden, none = runs["hidden"], runs["none"]
    assert hidden.answer() == none.answer()
    assert hidden.out.tombstoned is True
    assert _shapes(hidden.log) == _shapes(none.log)
    assert hidden.records == none.records == [("memory.delete", NS, {"ids": [MEMORY_ID]})]
    assert hidden.audit == none.audit
    assert hidden.labels_noted() == none.labels_noted()
    assert hidden.live == {(SHADOW, "a"): hidden_at} and none.live == {}
    assert hidden.work.store_parts_withheld and none.work.store_parts_withheld


async def test_a_kept_delete_beside_a_hidden_version_names_no_store_figures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a person's delete of their kept version, beside a version of the key
    they are not served, removes that version, answers otherwise than with no such version
    beside it, or names the statements it sent in its `Server-Timing` and ledger row: the
    kept version's removal retires the key's run ledger only when no other version keeps
    the key live, whoever reads that version, so its statements tell the two apart."""
    monkeypatch.setattr(labels, "_reader", lambda: (PERSON, Rows.ADMITTED))
    kept = _row(label=KEPT, version=_NEW)
    beside = _row(label=UNSEEN, version=_OLD, agent="b", memory_id=OTHER_ID)
    runs = {}
    for world, rows in (("hidden", [kept, beside]), ("none", [kept])):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, rows)
    hidden, none = runs["hidden"], runs["none"]
    assert hidden.answer() == none.answer()
    assert hidden.out.tombstoned is True
    assert hidden.records == none.records == [("memory.delete", NS, {"ids": [MEMORY_ID]})]
    assert hidden.audit == none.audit
    assert hidden.labels_noted() == none.labels_noted()
    assert hidden.live == {(SHADOW, "b"): _OLD} and none.live == {}
    assert hidden.work.store_parts_withheld and none.work.store_parts_withheld


async def test_the_versions_a_delete_is_served_go_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The control: a version under each name that the caller is served both go, in one
    removal when they hold one memory id."""
    rows = [_row(label=0, version=_OLD), _row(label=SEEN, version=_NEW)]
    run = await _deleted(monkeypatch, tmp_path / "run", rows)
    assert run.out.tombstoned is True
    assert run.records == [("memory.delete", NS, {"ids": [MEMORY_ID]})]
    assert run.live == {}
    got = await memory_repo.get_by_key_for_write(
        memory_repo.Identity(org=ORG, namespace=SHADOW, **WHO),
        KEY,
        strong=True,
        include_tombstoned=True,
        ch=hm.get_client(),
    )
    assert got is not None and got.tombstoned_at is not None
