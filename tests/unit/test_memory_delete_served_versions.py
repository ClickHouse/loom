"""memory.delete removes only the versions of a key its caller is served. A version stored
in the derived shadow under a label set the caller does not read, or under the namespace
itself carrying a removal the caller does not hold, stays live, and a key whose only
version is such a one answers as a key with none. Each case runs the same delete in a
world that holds the hidden version and in one that does not: the answers, the
governance records, the audit events, the call's audit row as the transport stores it, the
labels noted for the request's audit rows, whether the request touched a labelled row and
the notes are the same, and the answer's `Server-Timing` and ledger row name no statement
count or bytes read in either. The rows live in loom.memory on clickhouse-local, and
every row a case reads back is compared whole. `memory.delete_version` and
`memory.delete_unreadable` judge a summary their caller does not read without noting it,
alike, and every delete tells a summary its caller reads as a read of the key's versions
does."""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import server.memory.app.handlers as hm
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import audit_label, governance_journal, label_scope, naming, request_work
from server.core.hashing import hash_text, sha256_value
from server.core.label_scope import LabelScope, RequestedRow
from server.core.per_item_scope import Rows
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryDeleteInput, MemoryDeleteVersionInput
from server.memory.app import labels
from server.memory.app.provenance import writer_actor
from server.memory.store import key_write_lock
from server.memory.store.refusals import check_clickhouse as check_consent
from server.memory.store.rows import build_first_version_row
from server.observability import audit, degradations
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec, view

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.usefixtures("no_blacklisted_values"),
]

ORG, NS, KEY = "o", "n", "plan"
SHADOW = naming.shadow_of(NS)
MEMORY_ID = "00000000-0000-0000-0000-00000000000a"
OTHER_ID = "00000000-0000-0000-0000-00000000000b"
SUMMARY_ID = "00000000-0000-0000-0000-00000000000c"
SOURCE_ID = "00000000-0000-0000-0000-00000000000e"
RECORD_ID = "00000000-0000-0000-0000-0000000000d1"
WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
# The label sets of the shadow: the caller reads SEEN and KEPT, and not UNSEEN, OUTSIDE,
# a set of a namespace outside its reach, or WIDE, the person's kept set joined with it.
# MINE, and MINE_KEPT, a kept set of the person, are read on the caller's own rows alone,
# when a case's scope says so.
SEEN, UNSEEN, KEPT, OUTSIDE, WIDE, MINE, MINE_KEPT = 11, 22, 33, 44, 55, 66, 77
PERSON = "x@example.com"
_ENTRIES = {
    SEEN: ["r1#0"],
    UNSEEN: ["r2#0"],
    KEPT: ["r1#0", label_scope.kept_entry(PERSON)],
    OUTSIDE: ["r3#0"],
    WIDE: ["r1#0", "r3#0", label_scope.kept_entry(PERSON)],
    MINE: ["r1#0"],
    MINE_KEPT: ["r1#0", label_scope.kept_entry(PERSON)],
}
# A removal the caller does not hold: a row of the namespace itself that carries it is
# hidden from the caller.
GONE = "r9#0"
CALLER = AuthInfo(subject="user:u1", org=ORG, namespaces=("*",), roles=(), is_service_account=False)
_WRITTEN = datetime(2026, 1, 1)
_OLD, _NEW = 1_900_000_000_000_000_000, 1_900_000_005_000_000_000
# What a tombstone writes over the row it deletes; it carries every other column.
_TOMBSTONE_WRITES = frozenset(
    {"version", "updated_at", "tombstoned_at", "expires_at", "source_trace"}
)
# What the tombstone of a summary none of whose sources lives writes over it.
_SUMMARY_TOMBSTONE_WRITES = frozenset({"version", "updated_at", "tombstoned_at", "invalid_at"})
# What the downgrade of a summary a source of which lives writes over it.
_SUMMARY_DOWNGRADE_WRITES = frozenset({"version", "updated_at", "status", "tags"})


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
    """loom.memory and its history, the run ledger and the records on clickhouse-local,
    behind every client the delete reads and writes through."""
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
        ddl("memory_records"),
        ddl("delete_version_checks"),
        ddl("publication_requests"),
        ddl("namespaces"),
    )
    monkeypatch.setattr(hm, "get_client", lambda: ch)
    monkeypatch.setattr("server.memory.store.reads._default_client", lambda: ch)
    monkeypatch.setattr("server.memory.store.records._default_client", lambda: ch)
    for name in ("query_all", "query_one", "insert", "execute"):
        monkeypatch.setattr(ch_mod.get_client(), name, getattr(ch, name))
    return ch


def _loader(
    *, own_only: bool = False, requested: tuple[RequestedRow, ...] = ()
) -> Callable[..., Awaitable[LabelScope]]:
    """The caller's label scope loader. Its scope of the target reads the SEEN and KEPT
    sets of its shadow, and knows every set the shadow holds, as a loader that read the
    shadow whole does; it does not hold the removal GONE. With `own_only` it reads MINE and
    MINE_KEPT on the rows its request's writer wrote, and it reads the shadow's versions
    open publication requests name to it (`requested`)."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = {naming.shadow_of(t): (SEEN, KEPT) for t in targets or ()}
        return LabelScope(
            targets=targets,
            unheld={t: (GONE,) for t in targets or ()},
            shadows=shadows,
            loaded={s: frozenset(_ENTRIES) for s in shadows},
            kept={s: frozenset({KEPT, WIDE, MINE_KEPT}) for s in shadows},
            own_only={s: frozenset({MINE, MINE_KEPT}) for s in shadows} if own_only else {},
            own_actor=writer_actor() if own_only else "",
            requested={s: requested for s in shadows} if requested else {},
        )

    return load


@pytest.fixture(autouse=True)
def _wired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.memory.store.refusals.check_clickhouse", check_consent)

    async def nothing_announced(*_a: Any, **_kw: Any) -> bool:
        return False

    monkeypatch.setattr(label_scope, "_loader", _loader())
    monkeypatch.setattr(hm.webhooks, "announce", nothing_announced)


def _row(
    *,
    label: int,
    version: int,
    agent: str = "a",
    memory_id: str = MEMORY_ID,
    memory_key: str = KEY,
    memory_type: str = "procedural",
    removed: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    actor: str = "process:writer",
) -> dict[str, Any]:
    """A version of the key under the shadow, stored with label set `label`, or under the
    namespace itself with none (`label` 0), carrying the removals `removed`, under
    `agent`, written by `actor`."""
    value = f"steps of {label}"
    return build_first_version_row(
        {
            "org": ORG,
            "namespace": SHADOW if label else NS,
            **WHO,
            "agent": agent,
            "memory_id": memory_id,
            "memory_key": memory_key,
            "memory_type": memory_type,
            "value": json.dumps(value),
            "value_json": "{}",
            "content_sha256": sha256_value(value),
            "actor": actor,
            "source_class": "imported",
            "confidence": 1.0,
            "version": version,
            "label_set_id": label,
            "input_namespaces": _ENTRIES.get(label, []),
            "reach_removed": list(removed),
            "tags": list(tags),
        },
        now=_WRITTEN,
    )


# The key's procedure run ledger and the record its writer's row under the namespace
# itself wrote, as each delete's world holds them.
_RUN = {"org": ORG, "namespace": NS, "memory_key": KEY, "agent": "a", "ok": True}
_RECORD = {
    "record_id": RECORD_ID,
    "org": ORG,
    "namespace": NS,
    "schema_id": RECORD_ID,
    "schema_name": "requirement",
    "memory_key": KEY,
    "memory_id": MEMORY_ID,
    "identity_agent": "a",
    "record_json": json.dumps({"name": "plan"}),
    "version": 1,
}


async def _as(caller: AuthInfo | None, call: Callable[[], Awaitable[Any]]) -> Any:
    """`call` in a request made with `caller`, in a task of its own so the request's auth
    stays out of the test's context."""

    async def bound() -> Any:
        set_current_auth(caller)
        return await call()

    return await asyncio.create_task(bound())


class _Run:
    """What one delete answered and left: the answer, the statements it sent, the
    governance records and audit events it wrote, the subject of the call's own audit row
    as the transport stores it, whether the request touched a labelled row, its notes, the
    request's work bag, every row of loom.memory by (namespace, agent, key) as it reads
    before and after the call, the key's run ledger rows and its records' (status,
    tombstoned) after it."""

    def __init__(self) -> None:
        self.out: Any = None
        self.log: list[tuple[Any, ...]] = []
        self.records: list[tuple[str, str, dict[str, Any]]] = []
        self.audit: list[dict[str, Any]] = []
        self.subject: Any = None
        self.touched = False
        self.notes: list[str] = []
        self.work = request_work.RequestWork()
        self.before: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.after: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.runs = 0
        self.kind_records: list[tuple[str, bool]] = []

    def answer(self) -> Any:
        """The answer less its version, a fresh stamp on every call."""
        return (
            self.out.model_dump(exclude={"version"})
            if hasattr(self.out, "model_dump")
            else self.out
        )

    def labels_noted(self) -> list[Any]:
        return sorted(json.dumps(v, sort_keys=True, default=str) for v in self.work.row_labels)

    def live(self) -> dict[tuple[str, str, str], int]:
        """The live rows after the call, by (namespace, agent, key), with their version."""
        return {k: int(r["version"]) for k, r in self.after.items() if r["tombstoned_at"] is None}

    def kept_whole(self, at: tuple[str, str, str]) -> None:
        """The row at `at` reads back after the call exactly as it read before."""
        assert self.after[at] == self.before[at]

    def rewritten(self, at: tuple[str, str, str], writes: frozenset[str]) -> dict[str, Any]:
        """The row at `at` after the call, drawn above the row it read before, with every
        column as stored but `writes`."""
        head, stored = self.after[at], self.before[at]
        assert head["version"] > stored["version"]
        carried = {c: v for c, v in head.items() if c not in writes}
        assert carried == {c: v for c, v in stored.items() if c not in writes}
        return head

    def tombstoned(self, at: tuple[str, str, str], trace: str = "") -> None:
        """The row at `at` is the tombstone of the row it read before, with `trace` as its
        source_trace."""
        head = self.rewritten(at, _TOMBSTONE_WRITES)
        assert head["tombstoned_at"] is not None and head["expires_at"] is None
        assert head["source_trace"] == trace


async def _rows(ch: KeptCH) -> dict[tuple[str, str, str], dict[str, Any]]:
    rows = await ch.query_all("SELECT * FROM loom.memory FINAL")
    return {(r["namespace"], r["agent"], r["memory_key"]): r for r in rows}


async def _deleted(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    rows: list[dict[str, Any]],
    *,
    agent: str = "a",
    held: bool = False,
    op: str = "memory.delete",
) -> _Run:
    """`op` of the key under `agent` by the caller, over a world of `rows` and, when
    `held`, the key's run ledger and record: memory.delete, memory.delete_version of its
    version `_OLD` under the namespace itself, or memory.delete_unreadable's delete of its
    version under the shadow (`delete_unread_row`), whose call names no input."""
    run = _Run()
    ch = _world(monkeypatch, path)
    if rows:
        await ch.insert("loom.memory", rows)
    if held:
        await ch.insert("loom.procedure_runs", [_RUN])
        await ch.insert("loom.memory_records", [_RECORD])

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
    who = {**WHO, "agent": agent}
    body: Any = None
    call: Callable[[], Awaitable[Any]]
    if op == "memory.delete":
        body = MemoryDeleteInput(org=ORG, namespace=NS, memory_key=KEY, **who)
        call = functools.partial(hm.handle_memory_delete, body)
    elif op == "memory.delete_version":
        _no_lease(monkeypatch)
        body = MemoryDeleteVersionInput(org=ORG, namespace=NS, memory_key=KEY, version=_OLD, **who)
        call = functools.partial(hm.handle_memory_delete_version, body)
    else:
        identity = memory_repo.Identity(org=ORG, namespace=SHADOW, **who)
        unread = await memory_repo.get_by_key_for_write(identity, KEY, strong=True, ch=ch)
        call = functools.partial(hm.delete_unread_row, unread)
    run.before = await _rows(ch)
    with request_work.bind(run.work), degradations.scoped() as notes:
        ch.logging = True
        run.out = await _as(CALLER, call)
        ch.logging = False
        # The op's own audit row names its input; it takes the labels the request noted.
        if body is not None:
            run.subject = audit_label.stored_subject(ORG, NS, audit.input_subject(body))
        run.touched = request_work.touched_labelled()
    run.notes = [str(n) for n in notes]
    run.log = ch.log
    run.after = await _rows(ch)
    runs = await ch.query_all("SELECT count() AS n FROM loom.procedure_runs")
    run.runs = int(runs[0]["n"])
    found = await ch.query_all(
        "SELECT toString(status) AS status, tombstoned_at IS NOT NULL AS gone "
        "FROM loom.memory_records FINAL"
    )
    run.kind_records = [(str(r["status"]), bool(r["gone"])) for r in found]
    return run


def _no_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """The key write lock held in the process alone, as no lease table is set up."""

    @asynccontextmanager
    async def held(*_key: str) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", held)


def _shapes(log: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
    """The statements of `log` without their parameters: a tombstone's version and time
    are drawn from the clock on each run."""
    return [entry[:2] if entry[0] == "query" else entry for entry in log]


def _same_told(hidden: _Run, none: _Run) -> None:
    """What the caller can tell of either delete is the same: the answer, the records, the
    audit events, the call's audit row as stored, the labels noted for the request's audit
    rows, whether the request touched a labelled row (what its ledger row keeps) and the
    notes."""
    assert hidden.answer() == none.answer()
    assert hidden.records == none.records
    assert hidden.audit == none.audit
    assert hidden.subject == none.subject
    assert hidden.touched == none.touched
    assert hidden.labels_noted() == none.labels_noted()
    assert hidden.notes == none.notes


def _same_answers(hidden: _Run, none: _Run) -> None:
    """`_same_told`, and neither delete names a store figure."""
    _same_told(hidden, none)
    assert hidden.work.store_parts_withheld and none.work.store_parts_withheld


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
    _same_answers(hidden, none)
    assert hidden.out.tombstoned is False and hidden.out.found is False
    assert hidden.log == none.log
    assert hidden.records == []
    hidden.kept_whole((SHADOW, agent, KEY))
    assert hidden.live() == {(SHADOW, agent, KEY): _OLD} and none.live() == {}


# The two orders of a served version and a hidden one under the other name: the served one
# under the namespace itself and the hidden one in the shadow under a label set the
# caller does not read, or the served one in the shadow and the hidden one under the
# namespace itself carrying a removal the caller does not hold.
_ORDERS = {
    "served-target": ({"label": 0}, {"label": UNSEEN}),
    "served-shadow": ({"label": SEEN}, {"label": 0, "removed": (GONE,)}),
}


@pytest.mark.parametrize(
    ("order", "kind", "newer"),
    [
        ("served-target", "procedural", "served"),
        ("served-target", "procedural", "hidden"),
        ("served-target", "requirement", "served"),
        ("served-shadow", "procedural", "served"),
        ("served-shadow", "requirement", "served"),
    ],
)
async def test_a_delete_beside_a_hidden_version_leaves_it_and_its_keys_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, order: str, kind: str, newer: str
) -> None:
    """Fails when a delete of the version the caller is served also tombstones the key's
    version under the other name that the caller is not served (a previous build's write
    beside a labelled one, a proposal beside an accepted fact, a supersession that
    failed), deletes the key's run ledger while that version stays live, or answers,
    records or notes anything a delete of the same served version with no such version
    beside it does not. The hidden version may be the newer of the two or the older, under
    either name. The kind record is judged by its writer's row under the namespace
    itself: the hidden version keeps it there, where the record is its own, and not in
    the shadow, where the record holds the deleted version's text."""
    served_at, hidden_at = (_NEW, _OLD) if newer == "served" else (_OLD, _NEW)
    served_cols, hidden_cols = _ORDERS[order]
    served = _row(version=served_at, memory_type=kind, **served_cols)
    beside = _row(version=hidden_at, memory_type=kind, **hidden_cols)
    runs = {}
    for world, rows in (("hidden", [served, beside]), ("none", [served])):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, rows, held=True)
    hidden, none = runs["hidden"], runs["none"]
    _same_answers(hidden, none)
    assert hidden.out.tombstoned is True
    assert hidden.records == [("memory.delete", NS, {"ids": [MEMORY_ID]})]
    at, left = (served["namespace"], "a", KEY), (beside["namespace"], "a", KEY)
    hidden.tombstoned(at)
    none.tombstoned(at)
    hidden.kept_whole(left)
    assert hidden.live() == {left: hidden_at} and none.live() == {}
    # The run ledger stays while the hidden version does; only a procedure's goes.
    assert (hidden.runs, none.runs) == ((1, 0) if kind == "procedural" else (1, 1))
    active, retired = [("active", False)], [("tombstoned", True)]
    if kind != "requirement":
        assert hidden.kind_records == none.kind_records == active
    elif order == "served-shadow":
        assert (hidden.kind_records, none.kind_records) == (active, retired)
    else:
        assert hidden.kind_records == none.kind_records == retired


async def test_a_kept_delete_beside_a_hidden_version_judges_the_persons_summary_alike(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a person's delete of her kept version, beside a version of the key she is
    not served, removes that version, answers otherwise than with no such version beside
    it, judges the summary she built from her kept version otherwise, or names the
    statements it sent in its `Server-Timing` and ledger row. The summary carries her kept
    entry, so only she reads it, and it is judged by the versions she is served: in both
    worlds none of its sources is, and it goes. The key's run ledger stays while the
    version she cannot read keeps the key live."""
    monkeypatch.setattr(labels, "_reader", lambda: (PERSON, Rows.ADMITTED))
    kept = _row(label=KEPT, version=_NEW)
    beside = _row(label=UNSEEN, version=_OLD, agent="b", memory_id=OTHER_ID)
    summary = _row(
        label=KEPT,
        version=_NEW,
        memory_id=SUMMARY_ID,
        memory_key="summary",
        memory_type="semantic",
        tags=("consolidated", f"src:{KEY}"),
    )
    runs = {}
    for world, rows in (("hidden", [kept, beside, summary]), ("none", [kept, summary])):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, rows, held=True)
    hidden, none = runs["hidden"], runs["none"]
    _same_answers(hidden, none)
    assert hidden.out.tombstoned is True and hidden.out.dependents_tombstoned == 1
    assert hidden.records == [("memory.delete", NS, {"ids": [MEMORY_ID]})]
    for run in (hidden, none):
        run.tombstoned((SHADOW, "a", KEY))
        gone = run.rewritten((SHADOW, "a", "summary"), _SUMMARY_TOMBSTONE_WRITES)
        assert gone["tombstoned_at"] is not None and gone["invalid_at"] is not None
    hidden.kept_whole((SHADOW, "b", KEY))
    assert hidden.live() == {(SHADOW, "b", KEY): _OLD} and none.live() == {}
    assert (hidden.runs, none.runs) == (1, 0)


def _summary(label: int, *sources: str, actor: str = "process:writer") -> dict[str, Any]:
    """A live summary under the shadow, stored with label set `label`, built from the key
    and the keys `sources`, written by `actor`."""
    return _row(
        label=label,
        version=_NEW,
        memory_id=SUMMARY_ID,
        memory_key="summary",
        memory_type="semantic",
        tags=("consolidated", f"src:{KEY}", *(f"src:{s}" for s in sources)),
        actor=actor,
    )


def _source(label: int, key: str, *, actor: str = "process:writer") -> dict[str, Any]:
    """A live source of a summary under the shadow, stored with label set `label`."""
    return _row(
        label=label,
        version=_NEW,
        memory_id=SOURCE_ID,
        memory_key=key,
        memory_type="semantic",
        actor=actor,
    )


def _downgraded(run: _Run, at: tuple[str, str, str]) -> None:
    """The summary at `at` is downgraded: drawn above the row it read before, held for
    review with the key's stale-source tag, every other column as stored."""
    head = run.rewritten(at, _SUMMARY_DOWNGRADE_WRITES)
    assert head["tombstoned_at"] is None and head["status"] == "conflicted"
    assert head["tags"] == [*run.before[at]["tags"], f"stale-source:{KEY}"]


async def test_a_kept_delete_leaves_a_summary_its_caller_does_not_read_to_every_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a person's delete of her kept version judges a summary that carries her
    kept entry by what its caller is served although the caller does not read it: a bot
    that reads as her outside one of her namespaces deletes the version, and the summary
    she built from it and from a source of that namespace, which she reads and the bot
    does not, would go for a source only the bot is not served. Uncounted, it is judged
    as every other summary: downgraded once no version of the key lives, since its other
    source does, and left as it is while one the caller is not served keeps the key live.
    The answer is the same in both worlds."""
    monkeypatch.setattr(labels, "_reader", lambda: (PERSON, Rows.ADMITTED))
    kept = _row(label=KEPT, version=_NEW)
    beside = _row(label=UNSEEN, version=_OLD, agent="b", memory_id=OTHER_ID)
    rows = [kept, _source(OUTSIDE, "outside"), _summary(WIDE, "outside")]
    runs = {}
    for world, stored in (("hidden", [beside, *rows]), ("none", rows)):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, stored)
    hidden, none = runs["hidden"], runs["none"]
    _same_answers(hidden, none)
    assert (hidden.out.dependents_tombstoned, hidden.out.dependents_downgraded) == (0, 0)
    summary, source = (SHADOW, "a", "summary"), (SHADOW, "a", "outside")
    for run in (hidden, none):
        run.tombstoned((SHADOW, "a", KEY))
        run.kept_whole(source)
    hidden.kept_whole((SHADOW, "b", KEY))
    hidden.kept_whole(summary)
    _downgraded(none, summary)


async def test_a_kept_delete_counts_a_source_of_the_callers_own_rows_as_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a person's delete of her kept version judges her summary as if a source
    of a set she reads on her own rows alone, a version she wrote, were not served: a
    read of the key serves it (`labels.key_pair`), so the summary still has a source she
    is served and is downgraded, not tombstoned."""
    monkeypatch.setattr(labels, "_reader", lambda: (PERSON, Rows.ADMITTED))
    monkeypatch.setattr(label_scope, "_loader", _loader(own_only=True))

    async def own() -> str:
        return writer_actor()

    mine = _source(MINE, "mine", actor=await _as(CALLER, own))
    run = await _deleted(
        monkeypatch,
        tmp_path / "run",
        [_row(label=KEPT, version=_NEW), mine, _summary(KEPT, "mine")],
    )
    assert (run.out.dependents_tombstoned, run.out.dependents_downgraded) == (0, 1)
    run.tombstoned((SHADOW, "a", KEY))
    run.kept_whole((SHADOW, "a", "mine"))
    _downgraded(run, (SHADOW, "a", "summary"))


async def test_a_kept_delete_judges_a_summary_of_the_callers_own_rows_as_one_it_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a person's delete of her kept version treats her summary as one she does
    not read because it sits in a kept set she reads on her own rows alone, a summary she
    wrote: a read of the key's versions reads it (`labels.key_pair`), so it is judged by
    the versions she is served and counted, here tombstoned since none of its sources is,
    alike beside a version she is not served and with none."""
    monkeypatch.setattr(labels, "_reader", lambda: (PERSON, Rows.ADMITTED))
    monkeypatch.setattr(label_scope, "_loader", _loader(own_only=True))

    async def own() -> str:
        return writer_actor()

    summary = _summary(MINE_KEPT, actor=await _as(CALLER, own))
    rows = [_row(label=KEPT, version=_NEW), summary]
    beside = _row(label=UNSEEN, version=_OLD, agent="b", memory_id=OTHER_ID)
    runs = {}
    for world, stored in (("hidden", [beside, *rows]), ("none", rows)):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, stored)
    hidden, none = runs["hidden"], runs["none"]
    _same_answers(hidden, none)
    assert (hidden.out.dependents_tombstoned, hidden.out.dependents_downgraded) == (1, 0)
    for run in (hidden, none):
        run.tombstoned((SHADOW, "a", KEY))
        gone = run.rewritten((SHADOW, "a", "summary"), _SUMMARY_TOMBSTONE_WRITES)
        assert gone["tombstoned_at"] is not None and gone["invalid_at"] is not None
    hidden.kept_whole((SHADOW, "b", KEY))


# The version each op deletes: memory.delete_version the caller's own under the namespace
# itself, memory.delete_unreadable one of a label set nobody reads.
_DELETED = {"memory.delete_version": 0, "memory.delete_unreadable": UNSEEN}


@pytest.mark.parametrize("op", sorted(_DELETED))
async def test_a_summary_its_caller_does_not_read_is_judged_unnoted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, op: str
) -> None:
    """Fails when `memory.delete_version` or `memory.delete_unreadable` notes the label of
    a summary its caller does not read, which it judges once the key's version is gone:
    the call's audit rows would take that label, and its ledger row would mark a labelled
    row touched where a delete with no such summary marks none. The summary is judged all
    the same, and goes, since none of its sources lives."""
    deleted = _row(label=_DELETED[op], version=_OLD)
    runs = {}
    for world, rows in (("summary", [deleted, _summary(UNSEEN)]), ("none", [deleted])):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, rows, op=op)
    judged, none = runs["summary"], runs["none"]
    _same_told(judged, none)
    if op == "memory.delete_version":
        assert (judged.out.tombstoned, judged.out.dependents_tombstoned) == (True, 0)
    else:
        assert judged.out is True
    for run in (judged, none):
        assert run.after[(deleted["namespace"], "a", KEY)]["tombstoned_at"] is not None
    gone = judged.rewritten((SHADOW, "a", "summary"), _SUMMARY_TOMBSTONE_WRITES)
    assert gone["tombstoned_at"] is not None and gone["invalid_at"] is not None


async def test_a_kept_delete_judges_a_summary_its_caller_asked_for_as_one_it_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a person's delete of her kept version reads her summary without the
    memory id and content hash that name the version an open publication request lets
    her read, or tests them otherwise than a read of the key's versions does: she reads
    it, though not its label set, so it is judged by the versions she is served and
    counted, here tombstoned, alike beside a version she is not served and with none."""
    monkeypatch.setattr(labels, "_reader", lambda: (PERSON, Rows.ADMITTED))
    summary = _summary(WIDE)
    asked = RequestedRow(SUMMARY_ID, WIDE, hash_text(summary["content_sha256"]), NS)
    monkeypatch.setattr(label_scope, "_loader", _loader(requested=(asked,)))
    rows = [_row(label=KEPT, version=_NEW), summary]
    beside = _row(label=UNSEEN, version=_OLD, agent="b", memory_id=OTHER_ID)
    runs = {}
    for world, stored in (("hidden", [beside, *rows]), ("none", rows)):
        with monkeypatch.context() as m:
            runs[world] = await _deleted(m, tmp_path / world, stored)
    hidden, none = runs["hidden"], runs["none"]
    _same_answers(hidden, none)
    assert (hidden.out.dependents_tombstoned, hidden.out.dependents_downgraded) == (1, 0)
    for run in (hidden, none):
        run.tombstoned((SHADOW, "a", KEY))
        gone = run.rewritten((SHADOW, "a", "summary"), _SUMMARY_TOMBSTONE_WRITES)
        assert gone["tombstoned_at"] is not None and gone["invalid_at"] is not None
    hidden.kept_whole((SHADOW, "b", KEY))


# The version each delete of a summary's source removes, by op: memory.delete's and
# memory.delete_version's the caller's own under the namespace itself.
_SOURCE = {"memory.delete": 0, **_DELETED}


def _judged_as_read(run: _Run, op: str) -> None:
    """The summary of the key, which the caller reads, after `op` deleted the key's
    version: tombstoned, since none of its sources lives, counted and noted, or left as
    stored by `memory.delete_unreadable`, which leaves the summaries its caller reads."""
    at = (SHADOW, "a", "summary")
    if op == "memory.delete_unreadable":
        assert run.out is True
        run.kept_whole(at)
    else:
        assert (run.out.dependents_tombstoned, run.out.dependents_downgraded) == (1, 0)
        gone = run.rewritten(at, _SUMMARY_TOMBSTONE_WRITES)
        assert gone["tombstoned_at"] is not None and gone["invalid_at"] is not None
        assert (ORG, NS, SUMMARY_ID) in run.work.row_labels


@pytest.mark.parametrize("op", sorted(_SOURCE))
async def test_a_summary_its_caller_asked_for_is_one_it_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, op: str
) -> None:
    """Fails when a delete tests whether its caller reads a summary otherwise than a read
    of the key's versions does: a summary of a set the caller does not read, whose
    version an open publication request lets it read, would count as unread, so
    `memory.delete` and `memory.delete_version` would leave it out of the reply's count
    and note no label for it, and `memory.delete_unreadable`, which leaves the summaries
    its caller reads as they are, would tombstone it."""
    summary = _summary(OUTSIDE)
    asked = RequestedRow(SUMMARY_ID, OUTSIDE, hash_text(summary["content_sha256"]), NS)
    monkeypatch.setattr(label_scope, "_loader", _loader(requested=(asked,)))
    deleted = _row(label=_SOURCE[op], version=_OLD)
    run = await _deleted(monkeypatch, tmp_path / "run", [deleted, summary], op=op)
    assert run.after[(deleted["namespace"], "a", KEY)]["tombstoned_at"] is not None
    _judged_as_read(run, op)


@pytest.mark.parametrize("op", ["memory.delete", "memory.delete_version"])
async def test_a_summary_of_the_callers_own_rows_is_one_it_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, op: str
) -> None:
    """Fails when a delete under a scope with a set read on its caller's own rows (an
    in-process delete under a request that reads such sets) counts a summary of that set
    the caller wrote as unread: it would leave it out of the reply's count and note no
    label for it. `memory.delete_unreadable` loads its scope with no such set."""
    monkeypatch.setattr(label_scope, "_loader", _loader(own_only=True))

    async def own() -> str:
        return writer_actor()

    summary = _summary(MINE, actor=await _as(CALLER, own))
    deleted = _row(label=_SOURCE[op], version=_OLD)
    run = await _deleted(monkeypatch, tmp_path / "run", [deleted, summary], op=op)
    assert run.after[(deleted["namespace"], "a", KEY)]["tombstoned_at"] is not None
    _judged_as_read(run, op)


@pytest.mark.parametrize("world", ["hidden", "none"])
async def test_a_kept_delete_whose_served_read_fails_leaves_the_summaries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, world: str
) -> None:
    """Fails when a person's delete of her kept version judges her summary although the
    read of the versions she is served failed, the read that tells whether a version she
    is served keeps the key live, or the one that judges her summary: unread, nothing
    says the summary lost its evidence, and it stays as stored. The tombstone stands and
    the answer counts no summary."""
    from server.memory import store as memory_repo
    from server.memory.store import lifecycle

    async def unread(*_a: Any, **_kw: Any) -> set[str]:
        raise RuntimeError("the served versions could not be read")

    monkeypatch.setattr(lifecycle, "served_source_keys", unread)
    monkeypatch.setattr(memory_repo, "served_source_keys", unread)
    monkeypatch.setattr(labels, "_reader", lambda: (PERSON, Rows.ADMITTED))
    beside = [_row(label=UNSEEN, version=_OLD, agent="b", memory_id=OTHER_ID)]
    rows = [_row(label=KEPT, version=_NEW), *(beside if world == "hidden" else []), _summary(KEPT)]
    run = await _deleted(monkeypatch, tmp_path / "run", rows)
    assert run.out.tombstoned is True
    assert (run.out.dependents_tombstoned, run.out.dependents_downgraded) == (0, 0)
    run.tombstoned((SHADOW, "a", KEY))
    run.kept_whole((SHADOW, "a", "summary"))


async def test_the_versions_a_delete_is_served_go_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The control: a version under each name that the caller is served both go, in one
    removal when they hold one memory id, each tombstone carrying its row whole, and the
    key's run ledger and record go once."""
    rows = [_row(label=0, version=_OLD), _row(label=SEEN, version=_NEW)]
    run = await _deleted(monkeypatch, tmp_path / "run", rows, held=True)
    assert run.out.tombstoned is True
    assert run.records == [("memory.delete", NS, {"ids": [MEMORY_ID]})]
    run.tombstoned((SHADOW, "a", KEY))
    run.tombstoned((NS, "a", KEY), trace=hm.DELETED_LABEL_TRACE)
    assert run.live() == {}
    assert run.runs == 0
    assert run.work.store_parts_withheld
