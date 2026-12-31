"""namespace.rollback tells its caller nothing of a row of the derived shadow the caller's
label scope leaves out: the answer, its counts, `truncated`, the `as_of` bounds, the
refusals, the audit rows it is served and the statements the request counts are those of a
namespace without the row, while the rollback still returns the row to its version as of
the instant, apart from what it reports and after it answered, page by page to the last
key. A key of which the caller reads one row counts as it sees it change, and a rollback
sent again goes on past the keys an earlier one returned."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.memory.store as store
from server.core import audit_label, label_scope, leases, request_work
from server.core import ch as ch_module
from server.core.diagnostics import codes_only
from server.core.errors import ChecksRequiredError, ValidationError
from server.core.event_source import STORE_PARTS_WITHHELD
from server.core.past_time import record_bound_ns
from server.identity.api.models import NamespaceRollbackInput
from server.identity.app import namespace_rollback as handler
from server.memory.app import blacklist_guard
from server.memory.app import namespace_rollback as memory_rollback
from server.memory.domain import rollback as svc
from server.memory.domain.delete_marks import set_aside_trace
from server.memory.domain.record_kinds import SET_ASIDE_TAGS
from server.memory.store import key_slices
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_NS, _SHADOW = "n", "n~derived"
# Label sets: the caller's own kept rows, another person's, and a third of the caller's.
_MINE = (1, ("user:owner#kept",))
_THEIRS = (2, ("user:someone#kept",))
_OTHER = (3, ("user:owner#other",))
_READS_MINE = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1,)})
_READS_BOTH = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1, 2)})
_READS_MINE_AND_OTHER = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1, 3)})
_PREFIX = "notes/"
# The row kept for another person, under a key the caller may name.
_HIDDEN = f"{_PREFIX}k"
_GONE = datetime(2026, 1, 2)
# The pattern check itself, which the module's fixture replaces.
_FIND_MATCH = blacklist_guard.find_match


def _row(namespace: str, key: str, version: int, value: object, label: Any = None) -> Any:
    over: dict[str, Any] = {}
    if label is not None:
        over = {"label_set_id": label[0], "input_namespaces": label[1]}
    return store.MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace=namespace,
        agent="a",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_type="semantic",
        value=value,
        confidence=0.9,
        version=version,
        pinned=False,
        created_at=datetime(2026, 1, 1),
        expires_at=None,
        **over,
    )


def _state(row: Any) -> tuple[Any, ...]:
    """What the change read compares of a head and the version as of the instant."""
    return row.value, row.label_set_id, tuple(row.input_namespaces), row.tombstoned_at is None


class _World:
    """The namespace's and its shadow's history and heads as the rollback's reads find
    them, as the change read returns them (`store.rollback_change_rows`), with each read
    noted with whether the request counted it (`codes_only` is off), a required suite over
    `notes/` that holds every text when `required`, the heads only a person may change
    (`protected`), and the plans `apply_rollback` was handed, whose moves it writes over the
    heads as the real apply does: a statement counted for each key and each row written
    noted for the request's audit rows (`audit_label.note`), at a version of `clock` when
    set, stamped with the call's `applied_at`. The passes' marks are kept by name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> None:
        from server.knowledge.domain import suites
        from server.memory.app import suite_holds
        from server.memory.domain.suite_gate import Check, SuiteAnswer
        from server.memory.store import suite_gate

        self.scope = scope
        self.required = False
        # The keys, (namespace, key), whose head only a person may change.
        self.protected: set[tuple[str, str]] = set()
        # The keys the required suite covers.
        self.covered = _PREFIX
        self.at: dict[tuple[str, str], Any] = {}
        # The versions of a key with more than one, oldest first: the version then is the
        # newest at or before the instant.
        self.history: dict[tuple[str, str], list[Any]] = {}
        self.heads: dict[tuple[str, str], Any] = {}
        self.clock: datetime | None = None
        self.marks: dict[str, str] = {}
        self.reads: list[tuple[str, str, bool]] = []
        self.applied: list[tuple[str, list[str], bool]] = []
        self.audited: list[dict[str, Any]] = []
        # Each read of a shadow's rows, whether it ran under `op_named`.
        self.named: list[bool] = []
        # The pass leases taken, by name, and each name's holder.
        self.leased: list[str] = []
        self.locks: dict[str, asyncio.Lock] = {}
        self.version = 1_000
        # The rows the rollback wrote, and the heads it wrote them over, in write order.
        self.written: list[Any] = []
        self.replaced: list[Any] = []
        self.monkeypatch = monkeypatch

        def note(what: str, namespace: str) -> None:
            self.reads.append((what, namespace, not codes_only()))
            if namespace == _SHADOW and codes_only():
                self.named.append(ch_module._op_named_var.get())

        def versions(*names: str, readable: bool = False) -> list[int]:
            rows = [*self.at.items(), *self.heads.items()]
            rows += [(k, r) for k, kept in self.history.items() for r in kept]
            return [
                r.version for (ns, _), r in rows if ns in names and (not readable or self._reads(r))
            ]

        async def _earliest(org: str, namespace: str, **_k: object) -> int:
            # As the statement's name: the rows stored under it alone.
            note("earliest", namespace)
            return min(versions(namespace), default=0)

        async def _earliest_read(org: str, namespace: str, **_k: object) -> int:
            # The versions stored under the name that the caller reads.
            note("earliest", namespace)
            return min(versions(namespace, readable=True), default=0)

        async def _changes(
            org: str,
            namespace: str,
            version_at: int,
            *,
            memory_keys: list[str] | None = None,
            limit: int = 5000,
            keep_protected: bool = False,
            terms: Any = None,
            page: svc.Page | None = None,
            **_k: object,
        ) -> list[dict[str, Any]]:
            note("changes", namespace)
            rows = []
            after, upto = (page.after, page.upto) if page else (None, None)
            known = [*self.heads, *self.at, *self.history]
            for key in sorted({k for ns, k in known if ns == namespace}):
                if (
                    memory_keys
                    and key not in memory_keys
                    or after
                    and key <= after[-1]
                    or upto
                    and key > upto[-1]
                ):
                    continue
                head, was = self.heads.get((namespace, key)), self._then(namespace, key, version_at)
                v_now, v_at = (head.version if head else 0), (was.version if was else 0)
                if v_now == v_at:
                    continue
                # A head that holds what the version then held, a delete over a delete too.
                if (
                    head
                    and was
                    and (_state(head) == _state(was) or head.tombstoned_at and was.tombstoned_at)
                ):
                    continue
                gone = bool(head and head.tombstoned_at)
                row = {
                    "agent": "a",
                    "user_id": "-",
                    "session_id": "-",
                    "memory_key": key,
                    "version_now": v_now,
                    "tombstoned_now": int(gone),
                    "version_at": v_at,
                    "tombstoned_then": int(bool(was and was.tombstoned_at)),
                    "protected_now": int(
                        keep_protected and bool(head) and (namespace, key) in self.protected
                    ),
                    "settled": int(not head or (not was and gone)),
                }
                if terms is not None:
                    # The statement's terms: the keys the caller sees change, or those whose
                    # head it does not read.
                    now, then = bool(head) and self._reads(head), bool(was) and self._reads(was)
                    whole = (now or not head) and (then or not was)
                    one = bool(head and was) and (
                        now and not then or then and not was.tombstoned_at and not now
                    )
                    unseen = bool(head) and not now
                    if not (unseen if terms.unread else whole or one):
                        continue
                    row |= {"seen_now": int(now), "seen_at": int(then)}
                    if not terms.unread:
                        row["protected_now"] &= int(now)
                        row["settled"] = int(not head or gone and not then)
                        # A key that comes into the caller's reads: the version then alone.
                        row["one_row"] = int(bool(head) and then and not now)
                rows.append(row)
            # Counted over every key, past the bound too.
            counts = {
                "protected": sum(r["protected_now"] for r in rows),
                "seen_reinstate": sum(r.get("one_row", 0) for r in rows),
            }
            for row in rows:
                row |= counts
            if page is None:
                rows.sort(
                    key=lambda r: (
                        max(r["protected_now"], r["settled"]),
                        r.get("one_row", 0),
                        r["memory_key"],
                    )
                )
            return rows[: limit + 1]

        async def _incoming_labels(
            org: str, namespace: str, version_at: int, *, memory_keys: list[str], **k: Any
        ) -> list[dict[str, Any]]:
            # As the statement: the label of the version then of each named key that comes
            # into the caller's reads, past any bound.
            note("labels", namespace)
            rows = await _changes(
                org, namespace, version_at, memory_keys=memory_keys, limit=10**6, **k
            )
            labelled = {
                (r["memory_key"], label["label_set_id"]): label
                for r in rows
                if r["one_row"]
                for label in [
                    audit_label.label_of(self._then(namespace, r["memory_key"], version_at))
                ]
                if label is not None
            }
            columns = ("label_set_id", "reach_removed", "input_namespaces")
            return [
                {"memory_key": key, **{c: label[c] for c in columns}}
                for (key, _), label in sorted(labelled.items())
            ]

        async def _slice_end(
            org: str,
            after: Any,
            *,
            rows: int,
            namespace_filter: str,
            memory_keys: list[str] | None = None,
            **_k: object,
        ) -> Any:
            # The key `rows` heads past `after` in the namespace's key order, of the named
            # keys alone when named.
            keys = sorted(
                k
                for ns, k in self.heads
                if ns == namespace_filter
                and (not after or k > after[-1])
                and (not memory_keys or k in memory_keys)
            )
            return (namespace_filter, "a", "-", "-", keys[rows - 1]) if len(keys) >= rows else None

        @contextlib.asynccontextmanager
        async def _lease(name: str, *, ttl_s: float, **_k: object) -> AsyncIterator[None]:
            # One holder of a name at a time, as the lease store keeps it.
            async with self.locks.setdefault(name, asyncio.Lock()):
                self.leased.append(name)
                yield

        async def _take(
            name: str,
            *,
            holder: str,
            may_take_over: Any = None,
            raise_busy: bool = False,
            **_k: Any,
        ) -> object | None:
            # A mark, expired as soon as it is taken: taken over when the taker may.
            old = self.marks.get(name)
            if old is not None and not (may_take_over and await may_take_over(old)):
                if raise_busy:
                    raise leases.LeaseBusy(name, old)
                return None
            self.marks[name] = holder
            return object()

        async def _holder_row(name: str, **_k: object) -> leases.HolderRow | None:
            # A mark as the store holds it: stale once taken.
            held = self.marks.get(name)
            return None if held is None else leases.HolderRow(held, datetime.now(UTC), True)

        def summary(rows: Iterable[Any]) -> None:
            # As the client folds a statement's summary: the bytes of the values it read.
            sizes = [len(str(r.value)) for r in rows]
            request_work.note_ch_summary(
                {"read_rows": len(sizes), "read_bytes": sum(sizes), "elapsed_ns": 1}
            )

        async def _versions(org: str, ns: str, pairs: list, **_k: object) -> list:
            note("versions", ns)
            found = [r for r in self._rows(ns) if (r.memory_key, r.version) in pairs]
            summary(found)
            return found

        async def _heads(keys: list, **_k: object) -> dict:
            for ns in {k[1] for k in keys}:
                note("heads", ns)
            found = {k: self.heads[k[1], k[-1]] for k in keys if (k[1], k[-1]) in self.heads}
            summary(found.values())
            return found

        async def _cover(org: str, namespace: str, *, ch: object) -> suite_holds.Cover:
            note("cover", namespace)
            if not self.required:
                return suite_holds.Cover()
            return suite_holds.Cover(suites.coverage([("s", [], [self.covered])]), frozenset({"s"}))

        async def _reader(org: str, namespace: str, pairs: list, ch: object) -> SuiteAnswer:
            note("suite", namespace)
            named = [(org, namespace, key, sha) for key, sha in pairs]
            return SuiteAnswer(frozenset(named), {p: Check("s", 4, "missing") for p in named})

        async def _apply(
            org: str,
            namespace: str,
            plan: Any,
            *,
            applied: Any,
            applied_at: datetime,
            **_k: object,
        ) -> None:
            moves = plan.reinstate + plan.remove
            self.applied.append((namespace, [a.memory_key for a in moves], not codes_only()))
            for a in moves:
                head = self.heads[namespace, a.memory_key]
                if a.action == "reinstate":
                    (then,) = [
                        r
                        for r in self._rows(namespace)
                        if (r.memory_key, r.version) == (a.memory_key, a.version_to)
                    ]
                    over = {}
                else:
                    then, over = head, {"tombstoned_at": _GONE}
                written = then.model_copy(
                    update={"version": self._stamp(), "updated_at": applied_at, **over}
                )
                self.heads[namespace, a.memory_key] = written
                self.written.append(written)
                self.replaced.append(head)
                # As the real apply: a statement for the key, and its row noted.
                request_work.note_ch_summary({"read_rows": 1, "read_bytes": 8, "elapsed_ns": 9})
                audit_label.note(written)
                applied.noted(written, head)
            applied.reinstated += len(plan.reinstate)
            applied.removed += len(plan.remove)

        async def _emit(**kw: Any) -> None:
            # As the audit row stores it, with the labels of the rows the request noted.
            self.audited.append(
                audit_label.stored_subject(kw["org"], kw["namespace"], kw["subject"])
            )

        async def _nothing(*_a: object, **_k: object) -> None:
            return None

        async def _no_window(org: str, namespace: str) -> None:
            return None

        monkeypatch.setattr(store, "earliest_version_in_namespace", _earliest)
        monkeypatch.setattr(store, "earliest_readable_version", _earliest_read)

        async def _guarded(org: str, namespace: str, **_k: object) -> frozenset:
            return frozenset({(org, _NS)}) if self.protected else frozenset()

        monkeypatch.setattr(store, "rollback_change_rows", _changes)
        monkeypatch.setattr(store, "rollback_incoming_labels", _incoming_labels)
        monkeypatch.setattr(key_slices, "slice_end", _slice_end)
        monkeypatch.setattr(leases, "cluster_lease", _lease)
        monkeypatch.setattr(leases, "take", _take)
        monkeypatch.setattr(leases, "holder_row", _holder_row)
        monkeypatch.setattr(memory_rollback.protection_gate, "of", _guarded)
        monkeypatch.setattr(store, "fetch_version_rows", _versions)
        monkeypatch.setattr(store, "memory_rows_by_identity_keys", _heads)
        monkeypatch.setattr(suite_holds, "required_cover", _cover)
        monkeypatch.setattr(suite_gate, "_reader", _reader)
        monkeypatch.setattr(memory_rollback, "apply_rollback", _apply)
        monkeypatch.setattr(memory_rollback, "wait_published", _nothing)
        monkeypatch.setattr(handler.past_time, "window_days", _no_window)
        monkeypatch.setattr(handler, "get_client", lambda: object())
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
        monkeypatch.setattr("server.observability.audit.emit", _emit)
        monkeypatch.setattr("server.identity.app.namespace.resolve_subject", lambda _o: "human:t")

    def _rows(self, namespace: str) -> list[Any]:
        """Every version of `namespace` the history holds."""
        kept = [r for (ns, _), r in self.at.items() if ns == namespace]
        return kept + [r for (ns, _), rows in self.history.items() if ns == namespace for r in rows]

    def _then(self, namespace: str, key: str, version_at: int) -> Any:
        """The version of a key as of `version_at`: the newest of its history at or before
        it, else its one version then."""
        older = [r for r in self.history.get((namespace, key), []) if r.version <= version_at]
        return older[-1] if older else self.at.get((namespace, key))

    def _stamp(self) -> int:
        """The version of the next row written: past `clock`, when set."""
        self.version = max(self.version + 1, record_bound_ns(self.clock) + 1 if self.clock else 0)
        return self.version

    def _reads(self, *rows: Any) -> bool:
        return all(
            r is None or label_scope.admits(r, self.scope, table="loom.memory") for r in rows
        )

    def changed(
        self, namespace: str, key: str, label: Any = None, *, born: bool = False, now: Any = None
    ) -> None:
        """A key whose head was written after the instant: over the version it held at
        the instant, or, `born`, with no version then. The head carries `now`, a label
        other than the version's, when given."""
        if not born:
            self.at[namespace, key] = _row(namespace, key, 200, f"{key} then", label)
        self.heads[namespace, key] = _row(namespace, key, 300, f"{key} now", now or label)

    def counted(self) -> list[tuple[str, str]]:
        return [(what, ns) for what, ns, counted in self.reads if counted]

    def versions(self, namespace: str, key: str) -> list[Any]:
        """Every version of `key` stored under `namespace`, oldest first: its history, the
        heads the rollback wrote over and the rows it wrote."""
        rows = [*self._rows(namespace), *self.replaced, self.heads.get((namespace, key))]
        found = {
            r.version: r
            for r in rows
            if r is not None and (r.namespace, r.memory_key) == (namespace, key)
        }
        return [found[v] for v in sorted(found)]

    def listed(self, key: str, scope: label_scope.LabelScope) -> list[tuple[str, bool]]:
        """What `memory.history` lists a reader of `scope` of the shadow's `key`, newest
        first, as (value, deleted): each version the scope admits, judged by its own label
        (`store.list_history`), and nothing when the head check does not serve the key
        (`past_time.head_verdict`) over the head as the scope reads it, so a head it does
        not admit drops the key, and the bounds of every version (`store.bounds_and_heads`)."""
        from server.memory.app.past_time import head_verdict
        from server.memory.store.past_time import Head, KeyBounds

        rows = self.versions(_SHADOW, key)
        head = self.heads.get((_SHADOW, key))
        read = head is not None and label_scope.admits(head, scope, table="loom.memory")
        bounds = KeyBounds(
            newest=rows[-1].version,
            last_delete=max((r.version for r in rows if r.tombstoned_at), default=None),
            next_above=None,
            anonymized_through=None,
            high=False,
            first_write=rows[0].created_at,
            newest_sha256=str(rows[-1].content_sha256),
            newest_status=rows[-1].status,
        )
        seen = (
            Head(head.version, head.tombstoned_at, None, head.created_at, head.status)
            if read
            else None
        )
        if head_verdict(seen, bounds, None, datetime.now(UTC)) != "serve":
            return []
        return [
            (str(r.value), r.tombstoned_at is not None)
            for r in reversed(rows)
            if label_scope.admits(r, scope, table="loom.memory")
        ]

    async def revisions(self, scope: label_scope.LabelScope) -> list[dict[str, Any]]:
        """The subjects of the `memory.revision` rows a reader of `scope` is served of
        those the Postgres authority's commit writes for the rows the rollback wrote, one
        for each row, labelled as it is (`pg_publish.audit_row_for`)."""
        from server.memory.store import pg_publish

        subjects = [
            pg_publish.audit_row_for(r.model_dump(), request_id="r", writer="human:t")["subject"]
            for r in self.written
        ]
        with self.monkeypatch.context() as m:
            m.setattr(label_scope, "scope", AsyncMock(return_value=scope))
            served = await audit_label.served("o", subjects)
        return [json.loads(s) for s, ok in zip(subjects, served, strict=True) if ok]

    def shown(self, key: str) -> str | None:
        """The value the caller reads at `key` of the shadow, None for none."""
        head = self.heads.get((_SHADOW, key))
        if head is None or head.tombstoned_at or not self._reads(head):
            return None
        return str(head.value)


def _world(monkeypatch: pytest.MonkeyPatch, *, hidden: bool, scope: Any = _READS_MINE) -> _World:
    """A namespace key, a key of the shadow kept for the caller, a key born in the shadow
    under the caller's label after the instant, and with `hidden` a key of the shadow kept
    for another person: each changed after the instant."""
    world = _World(monkeypatch, scope)
    world.changed(_NS, f"{_PREFIX}plain")
    world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
    world.changed(_SHADOW, f"{_PREFIX}new", _MINE, born=True)
    if hidden:
        world.changed(_SHADOW, _HIDDEN, _THEIRS)
    return world


async def _rollback(**over: Any) -> Any:
    """The rollback's answer, once the pass it leaves after the answer ended."""
    out = await handler.handle_namespace_rollback(_input(**over))
    await _pass_done()
    return out


def _input(*, dry_run: bool, **over: Any) -> NamespaceRollbackInput:
    fields = {"org": "o", "namespace": _NS, "as_of": datetime.now(UTC), "dry_run": dry_run}
    return NamespaceRollbackInput(**(fields | over))


def _answer(out: Any) -> dict[str, Any]:
    """The answer less the instants the call stamps."""
    return out.model_dump(exclude={"as_of", "version_at", "applied_at"}) | {
        "applied": out.applied_at is not None
    }


def _audit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if k not in ("as_of", "version_at")} for r in rows]


async def _served(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Those of the audit rows `rows` the caller is served (`audit_label.served`)."""
    subjects = [json.dumps(r, default=str) for r in rows]
    return [r for r, ok in zip(rows, await audit_label.served("o", subjects), strict=True) if ok]


def _pass_done() -> Any:
    """The passes the rollbacks left after their answers, once they ended."""
    return asyncio.gather(
        *(t for t in asyncio.all_tasks() if t.get_name() == memory_rollback.APART_TASK)
    )


_CALLS = [
    pytest.param({}, id="every-key"),
    pytest.param({"memory_keys": [_HIDDEN]}, id="the-hidden-key-named"),
    pytest.param({"max_keys": 2}, id="bound-of-two"),
]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("over", _CALLS)
async def test_a_row_the_caller_does_not_read_changes_nothing_the_call_reports(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, over: dict[str, Any]
) -> None:
    """Fails when the answer of a dry run or of an applied rollback (its counts, sample,
    `truncated` and `held_total`), the audit rows the caller is served, or the statements
    the request counts differ with a row of the shadow kept for another person that
    changed after the instant: its key counted, its key filling the bound of `max_keys`,
    or a read of it counted, tells the caller that a row it may not read exists and
    changed."""
    seen = []
    for hidden in (False, True):
        world = _world(monkeypatch, hidden=hidden)
        out = await _rollback(dry_run=dry_run, **over)
        seen.append((_answer(out), _audit(await _served(world.audited)), world.counted()))
    assert seen[0] == seen[1]
    answer, _, _ = seen[1]
    assert _HIDDEN not in str(answer)
    if over == {"max_keys": 2}:
        assert (answer["reinstate"], answer["remove"], answer["truncated"]) == (2, 0, True)


@pytest.mark.parametrize("over", _CALLS)
async def test_a_held_row_the_caller_does_not_read_holds_nothing_it_is_told(
    monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    """A required suite holds every text. Fails when `held_total`, the 409 of an apply
    or its message count the held row kept for another person, or when the reads the
    request counts differ with it."""
    seen = []
    for hidden in (False, True):
        world = _world(monkeypatch, hidden=hidden)
        world.required = True
        out = await _rollback(dry_run=True, **over)
        refused: Any = None
        try:
            await _rollback(dry_run=False, **over)
        except ChecksRequiredError as e:
            refused = (e.message, e.extra)
        seen.append((_answer(out), refused, world.counted(), world.applied))
    assert seen[0] == seen[1]
    # Held, the hidden row is not written either.
    assert seen[1][3] == []


async def test_a_caller_who_reads_the_row_has_it_counted_and_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row is left out for a caller whose label scope admits it."""
    _world(monkeypatch, hidden=True, scope=_READS_BOTH)
    out = await _rollback(dry_run=True)
    assert (out.reinstate, out.remove) == (3, 1)
    assert _HIDDEN in [m["memory_key"] for m in out.sample]


async def test_the_row_the_caller_does_not_read_is_rolled_back_after_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An applied rollback returns the row to its version as of the instant, by the
    shadow's own history, once it answered, as work the request does not count. Fails
    when it is left, applied with the caller's keys or before the answer, applied by a
    dry run, or read as counted work."""
    world = _world(monkeypatch, hidden=True)
    await _rollback(dry_run=True)
    assert world.applied == []

    out = await handler.handle_namespace_rollback(_input(dry_run=False))
    caller = [
        (_NS, [f"{_PREFIX}plain"], True),
        (_SHADOW, [f"{_PREFIX}mine", f"{_PREFIX}new"], True),
    ]
    assert world.applied == caller
    await _rollback(dry_run=True)
    assert world.applied == [*caller, (_SHADOW, [_HIDDEN], False)]
    assert world.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} then"
    assert (out.reinstate, out.remove) == (2, 1)
    assert [a["reinstate"] for a in await _served(world.audited)] == [2]
    # Every read of the shadow's rows the request does not count names its op.
    assert world.named and all(world.named)


async def test_a_rollback_of_the_hidden_row_alone_leaves_no_audit_row_the_caller_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an applied rollback whose only change is a row the caller does not read
    answers otherwise than one that changes nothing, or leaves an audit row the caller is
    served."""
    world = _world(monkeypatch, hidden=True)
    out = await _rollback(dry_run=False, memory_keys=[_HIDDEN])
    assert (out.reinstate, out.remove, out.applied_at) == (0, 0, None)
    assert await _served(world.audited) == []
    assert world.applied == [(_SHADOW, [_HIDDEN], False)]


async def test_a_hidden_row_a_check_refuses_is_left_and_tells_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row the caller does not read that a required suite holds, that a blacklist
    pattern refuses, or whose apply fails, is left as it is: the rollback of the keys
    the caller reads lands and answers as it does without the row. Fails when such a row
    is written, refuses or fails the call, or counts a hit of the pattern, which whoever
    reads the blacklist reads."""
    from server.memory.app import blacklist_guard

    world = _world(monkeypatch, hidden=True)
    world.required = True
    world.heads.pop((_NS, f"{_PREFIX}plain"))
    world.heads.pop((_SHADOW, f"{_PREFIX}mine"))
    out = await _rollback(dry_run=False)
    assert (out.reinstate, out.remove, out.held_total) == (0, 1, 0)
    assert world.applied == [(_SHADOW, [f"{_PREFIX}new"], True)]

    world.required, world.applied = False, []
    world.heads[_SHADOW, f"{_PREFIX}new"] = _row(_SHADOW, f"{_PREFIX}new", 301, "again", _MINE)
    hit = blacklist_guard.BlacklistPattern("p-1", "o", _NS, "k then", "substring", "org", "no")
    matched = AsyncMock(side_effect=lambda **kw: hit if "k then" in kw["value"] else None)
    note_hit = AsyncMock()
    monkeypatch.setattr(blacklist_guard, "find_match", matched)
    monkeypatch.setattr(blacklist_guard, "note_hit", note_hit)
    out = await _rollback(dry_run=False)
    assert (out.reinstate, out.remove) == (0, 1)
    assert world.applied == [(_SHADOW, [f"{_PREFIX}new"], True)]
    assert matched.await_count and not note_hit.await_count
    monkeypatch.setattr(blacklist_guard, "find_match", AsyncMock(return_value=None))

    async def _fails(*_a: object, **_k: object) -> None:
        raise ConnectionError("no replica answered")

    monkeypatch.setattr(memory_rollback, "apply_rollback", _fails)
    world.heads.pop((_SHADOW, f"{_PREFIX}new"))
    audited = list(world.audited)
    out = await _rollback(dry_run=False)
    assert (out.reinstate, out.remove, out.applied_at) == (0, 0, None)
    # The pass wrote nothing and did not complete: its row says so, served to no reader.
    (row,) = world.audited[len(audited) :]
    assert (row["completed"], row[audit_label.FIELD]) == (False, [audit_label.unread_entry(_NS)])
    assert await _served(world.audited) == await _served(audited)
    assert world.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} now"


async def test_the_earliest_version_is_read_from_the_rows_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace holds no version, and its shadow holds only the row kept for another
    person. Fails when the refusal of an instant before the history, or of a namespace
    with none, is not the same as for a shadow without that row: the namespace's own read
    takes the shadow's rows by its name too."""
    seen = []
    for hidden in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        if hidden:
            world.changed(_SHADOW, _HIDDEN, _THEIRS)
        with pytest.raises(ValidationError) as refused:
            await _rollback(dry_run=True)
        seen.append((str(refused.value), world.counted()))
    assert seen[0] == seen[1]
    assert "has no version history to roll back to" in seen[0][0]

    seen.clear()
    as_of = datetime.now(UTC) - timedelta(days=1)
    for hidden in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
        # Every version of the caller's row is after the instant; the hidden row's
        # first is before it.
        later = record_bound_ns(as_of) + 1_000
        world.at[_SHADOW, f"{_PREFIX}mine"] = _row(_SHADOW, f"{_PREFIX}mine", later, "x", _MINE)
        world.heads[_SHADOW, f"{_PREFIX}mine"] = _row(
            _SHADOW, f"{_PREFIX}mine", later + 1, "y", _MINE
        )
        if hidden:
            world.changed(_SHADOW, _HIDDEN, _THEIRS)
        with pytest.raises(ValidationError) as refused:
            await handler.handle_namespace_rollback(
                NamespaceRollbackInput(org="o", namespace=_NS, as_of=as_of)
            )
        seen.append((str(refused.value), world.counted()))
    assert seen[0] == seen[1]
    assert "predates this namespace's version history" in seen[0][0]


async def test_a_key_the_caller_reads_one_row_of_counts_as_it_sees_it_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key kept for the caller at the instant and for another person now comes back
    into the caller's reads; one kept for another person then and for the caller now
    leaves them; one whose row the caller reads is a delete leaves it as it was, gone
    already. Fails when the dry run does not count and name the first as reinstated and
    the second as removed with no version the caller does not read, and the third as gone
    already, when the applied rollback answers otherwise than the dry run, when what the
    caller reads afterwards is not what the dry run said, or when a version the caller
    does not read is written over a head it reads: the second is the call's to tombstone
    under its head's label, the third is left, and the pass writes the first alone."""
    world = _World(monkeypatch, _READS_MINE)
    back, away, deleted = f"{_PREFIX}back", f"{_PREFIX}away", f"{_PREFIX}deleted"
    world.changed(_SHADOW, back, _MINE, now=_THEIRS)
    world.changed(_SHADOW, away, _THEIRS, now=_MINE)
    world.changed(_SHADOW, deleted, _THEIRS, now=_MINE)
    world.heads[_SHADOW, deleted] = world.heads[_SHADOW, deleted].model_copy(
        update={"tombstoned_at": _GONE}
    )
    before = {k: world.shown(k) for k in (back, away, deleted)}
    assert before == {back: None, away: f"{away} now", deleted: None}

    planned = await _rollback(dry_run=True)
    assert (planned.reinstate, planned.remove, planned.skipped_already_gone) == (1, 1, 1)
    assert {m["memory_key"]: m for m in planned.sample} == {
        back: {
            "memory_key": back,
            "agent": "a",
            "action": "reinstate",
            "version_from": 0,
            "version_to": 200,
        },
        away: {
            "memory_key": away,
            "agent": "a",
            "action": "remove",
            "version_from": 300,
            "version_to": 0,
        },
    }
    applied = await _rollback(dry_run=False)
    assert _answer(applied) == _answer(planned) | {"dry_run": False, "applied": True}
    caller, written = world.audited
    assert (caller["reinstate"], caller["remove"]) == (1, 1)
    assert (written["reinstate"], written["remove"], written["apart"]) == (1, 0, True)
    assert world.applied == [(_SHADOW, [away], True), (_SHADOW, [back], False)]
    after = {k: world.shown(k) for k in (back, away, deleted)}
    assert after == {back: f"{back} then", away: None, deleted: None}
    for key in (away, deleted):
        head = world.heads[_SHADOW, key]
        assert (head.value, head.label_set_id, bool(head.tombstoned_at)) == (f"{key} now", 1, True)


async def test_a_rollback_sent_again_goes_on_past_the_keys_it_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five keys of the caller and five kept for another person changed, and each call
    takes two of the caller's. Fails when a call sent again plans a key an earlier one
    returned, so `truncated` never clears and the keys past the first two are never
    written, or when the pass does not write every key kept for the other person at the
    first call."""
    world = _World(monkeypatch, _READS_MINE)
    for i in range(5):
        world.changed(_SHADOW, f"{_PREFIX}mine{i}", _MINE)
        world.changed(_SHADOW, f"{_PREFIX}theirs{i}", _THEIRS)
    answers, hidden = [], []
    for _ in range(4):
        out = await _rollback(dry_run=False, max_keys=2)
        answers.append((out.reinstate, out.truncated))
        hidden.append(sum(len(keys) for ns, keys, counted in world.applied if not counted))
        world.applied = []
    assert answers == [(2, True), (2, True), (1, False), (0, False)]
    assert hidden == [5, 0, 0, 0]
    assert all(head.value.endswith(" then") for head in world.heads.values())


async def test_the_pass_goes_past_the_keys_it_leaves_to_the_last_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two keys kept for another person that a required suite holds come first, then three
    more, and the pass reads two keys a page. Fails when the pass stops at a bound of
    `max_keys` or at the keys it leaves, so a rollback sent again plans the same held keys
    and never writes the others."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_NS, "e/plain")
    world.required, world.covered = True, "held/"
    for i in range(2):
        world.changed(_SHADOW, f"held/{i}", _THEIRS)
    theirs = [f"{_PREFIX}theirs{i}" for i in range(3)]
    for key in theirs:
        world.changed(_SHADOW, key, _THEIRS)
    monkeypatch.setattr(memory_rollback, "_PAGE", 2, raising=False)
    out = await _rollback(dry_run=False, max_keys=1)
    assert (out.reinstate, out.remove, out.truncated) == (1, 0, False)
    assert [keys for ns, keys, _ in world.applied if ns == _SHADOW] == [theirs[:2], theirs[2:]]
    assert [world.heads[_SHADOW, k].value for k in ("held/0", *theirs)] == [
        "held/0 now",
        *(f"{k} then" for k in theirs),
    ]


async def test_a_shutdown_waits_for_the_pass_then_stops_it_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the shutdown drain does not wait for a pass, or leaves one running past
    its wait without a log that names the namespace and the instant and says that the
    next rollback to that instant finishes it, or when the pass it stops before it counts
    a key leaves no audit row that says it did not complete, served to no reader."""
    world = _world(monkeypatch, hidden=True)
    release = asyncio.Event()
    reads = store.rollback_change_rows

    async def _held(*a: Any, terms: Any = None, **k: Any) -> list[dict[str, Any]]:
        if terms is not None and terms.unread:
            await release.wait()
        return await reads(*a, terms=terms, **k)

    monkeypatch.setattr(store, "rollback_change_rows", _held)
    asked = _input(dry_run=False)
    await handler.handle_namespace_rollback(asked)
    with caplog.at_level(logging.WARNING, logger=memory_rollback.__name__):
        assert await memory_rollback.drain_passes(timeout_s=0.01) == 1
    assert f"namespace.rollback of o/{_NS} to {asked.as_of.isoformat()} stopped" in caplog.text
    assert "the next rollback of the namespace to that instant" in caplog.text
    assert world.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} now"
    (stopped,) = [a for a in world.audited if a.get("apart")]
    assert {k: stopped[k] for k in ("reinstate", "remove", "left", "completed")} == {
        "reinstate": 0,
        "remove": 0,
        "left": 0,
        "completed": False,
    }
    assert stopped["skipped_protected"] == 0
    assert stopped[audit_label.FIELD] == [audit_label.unread_entry(_NS)]
    assert await memory_rollback.drain_passes(timeout_s=1.0) == 0

    caplog.clear()
    release.set()
    await handler.handle_namespace_rollback(asked)
    with caplog.at_level(logging.WARNING, logger=memory_rollback.__name__):
        assert await memory_rollback.drain_passes(timeout_s=5.0) == 1
    assert "stopped at shutdown" not in caplog.text
    assert world.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} then"


async def test_a_pass_a_shutdown_stops_after_a_page_is_audited_as_not_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two keys kept for another person and a page of one key: the first page lands, and
    the read of the second waits until the shutdown drain stops the pass. Fails when the
    pass's audit row says it completed, or does not count the key the first page wrote."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_NS, "e/plain")
    theirs = [f"{_PREFIX}theirs{i}" for i in range(2)]
    for key in theirs:
        world.changed(_SHADOW, key, _THEIRS)
    monkeypatch.setattr(memory_rollback, "_PAGE", 1)
    reads = store.rollback_change_rows
    second, never = asyncio.Event(), asyncio.Event()

    async def _second_page_waits(*a: Any, page: Any = None, **k: Any) -> list[dict[str, Any]]:
        if page is not None and page.after is not None:
            second.set()
            await never.wait()
        return await reads(*a, page=page, **k)

    monkeypatch.setattr(store, "rollback_change_rows", _second_page_waits)
    await handler.handle_namespace_rollback(_input(dry_run=False))
    await asyncio.wait_for(second.wait(), timeout=5)
    assert await memory_rollback.drain_passes(timeout_s=0.01) == 1
    written = [a for a in world.audited if a.get("apart")]
    assert [(a["reinstate"], a["completed"]) for a in written] == [(1, False)]
    assert [world.heads[_SHADOW, k].value for k in theirs] == [
        f"{theirs[0]} then",
        f"{theirs[1]} now",
    ]


async def test_a_long_pass_checks_each_value_by_its_own_regex_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six keys kept for another person, and a regex whose work budget holds three of
    their values. Fails when the pass spends the request's budget, so the keys past it read
    as too long to check and are left without a word."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_NS, "e/plain")
    theirs = [f"{_PREFIX}theirs{i}" for i in range(6)]
    for key in theirs:
        world.changed(_SHADOW, key, _THEIRS)
    regex = blacklist_guard.compile_regex(r"\bssn\b")
    pattern = blacklist_guard.BlacklistPattern(
        "r", "o", _NS, r"\bssn\b", "regex", "namespace", "", regex
    )
    monkeypatch.setattr(blacklist_guard, "find_match", _FIND_MATCH)
    monkeypatch.setattr(blacklist_guard, "_ensure_loaded", AsyncMock(return_value=None))
    monkeypatch.setattr(blacklist_guard, "_cache", blacklist_guard._by_org([pattern]))
    size = len(f"{theirs[0]} then".encode())
    monkeypatch.setattr(blacklist_guard, "REGEX_WORK_BUDGET", 3 * size * regex.programsize)
    blacklist_guard.begin_request_budget()
    await _rollback(dry_run=False)
    assert [world.heads[_SHADOW, k].value for k in theirs] == [f"{k} then" for k in theirs]


async def test_keys_no_plan_writes_take_no_place_in_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two keys of the namespace born after the instant and deleted since, and one key of
    the shadow the caller reads, under a bound of two. Fails when the namespace's settled
    keys use up the bound the shadow's read shares, so `truncated` asks for a call that
    finds the same key."""
    world = _World(monkeypatch, _READS_MINE)
    for key in ("a/gone", "b/gone"):
        world.changed(_NS, key, born=True)
        world.heads[_NS, key] = world.heads[_NS, key].model_copy(update={"tombstoned_at": _GONE})
    world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
    out = await _rollback(dry_run=True, max_keys=2)
    assert (out.reinstate, out.skipped_already_gone, out.truncated) == (1, 2, False)


async def test_protected_keys_take_no_place_in_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two keys of the namespace whose heads only a person may change, and one key of the
    shadow the caller reads, under a bound of two. Fails when the protected keys use up the
    bound the shadow's read shares, so the caller's key is left past it and `truncated`
    asks for a call that finds the same keys."""
    world = _World(monkeypatch, _READS_MINE)
    for key in ("a/pinned", "b/pinned"):
        world.changed(_NS, key)
        world.protected.add((_NS, key))
    world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
    out = await _rollback(dry_run=True, max_keys=2)
    assert (out.reinstate, out.skipped_protected, out.truncated) == (1, 2, False)


async def test_keys_the_caller_reads_one_row_of_are_counted_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key of the caller's own and three that come back into its reads (kept for it then,
    for another person now), under a bound of one key. Fails when the keys that come back
    take a place in the bound, so `truncated` asks for another call, or when those past the
    bound, which the pass writes, are counted neither in the answer nor in the audit row the
    caller is served."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
    back = [f"{_PREFIX}back{i}" for i in range(3)]
    for key in back:
        world.changed(_SHADOW, key, _MINE, now=_THEIRS)
    planned = await _rollback(dry_run=True, max_keys=1)
    assert (planned.reinstate, planned.truncated) == (4, False)
    out = await _rollback(dry_run=False, max_keys=1)
    assert _answer(out) == _answer(planned) | {"dry_run": False, "applied": True}
    assert [a["reinstate"] for a in await _served(world.audited)] == [4]
    assert [world.shown(k) for k in back] == [f"{k} then" for k in back]


async def test_keys_the_pass_leaves_take_no_place_in_the_bound_and_are_audited_as_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two keys that come back into the caller's reads, which a required suite holds, so the
    pass leaves them, beside a key of the caller's own, under a bound of one key, sent
    twice. Fails when they set `truncated` on every call, when the pass writes them, or when
    its audit row does not count them as left or is served to the caller, who does not read
    their heads."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
    world.required, world.covered = True, "held/"
    held = ["held/0", "held/1"]
    for key in held:
        world.changed(_SHADOW, key, _MINE, now=_THEIRS)
    answers = []
    for _ in range(2):
        out = await _rollback(dry_run=False, max_keys=1)
        answers.append((out.reinstate, out.truncated))
    assert answers == [(3, False), (2, False)]
    assert [world.heads[_SHADOW, k].value for k in held] == [f"{k} now" for k in held]
    written = [(a["reinstate"], a["left"]) for a in world.audited if a.get("apart")]
    assert written == [(0, 2), (0, 2)]
    assert [a["reinstate"] for a in await _served(world.audited)] == [3, 2]


async def test_a_delete_the_caller_reads_over_a_version_it_does_not_is_gone_already(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller's key was born after the instant and deleted since, or its delete is
    written over a version kept for another person then. Fails when the two answer
    differently, whole or under a bound of one key: the second not counted under
    `skipped_already_gone`, or not settled, so it takes a place in the bound and sets
    `truncated`. Fails too when the pass writes that version over the delete the caller
    reads, which would drop the key from its history where the first stays listed."""
    key = f"{_PREFIX}deleted"
    seen = []
    for hidden in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
        world.changed(_SHADOW, key, _THEIRS, born=not hidden, now=_MINE)
        world.heads[_SHADOW, key] = world.heads[_SHADOW, key].model_copy(
            update={"tombstoned_at": _GONE}
        )
        answers = [_answer(await _rollback(dry_run=True, **over)) for over in ({}, {"max_keys": 1})]
        applied = await _rollback(dry_run=False)
        seen.append((answers, _answer(applied), _audit(await _served(world.audited))))
        assert (applied.reinstate, applied.skipped_already_gone, applied.truncated) == (1, 1, False)
        assert (world.heads[_SHADOW, key].value, world.applied[-1][1]) == (
            f"{key} now",
            [f"{_PREFIX}mine"],
        )
    assert seen[0] == seen[1]
    assert [a["truncated"] for a in seen[1][0]] == [False, False]


async def test_a_write_after_the_answer_to_a_hidden_key_is_not_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key kept for another person is written once the rollback answered, before its
    pass runs. Fails when the pass writes the version as of the instant over that write."""
    world = _world(monkeypatch, hidden=True)
    await handler.handle_namespace_rollback(_input(dry_run=False))
    since = record_bound_ns(datetime.now(UTC)) + 1
    world.heads[_SHADOW, _HIDDEN] = world.heads[_SHADOW, _HIDDEN].model_copy(
        update={"version": since, "value": "written since"}
    )
    await _pass_done()
    assert world.heads[_SHADOW, _HIDDEN].value == "written since"


@pytest.mark.parametrize("write", ["tombstone-by-id", "supersede"])
async def test_a_head_deleted_after_the_call_by_a_write_that_keeps_its_stamp_is_left(
    monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """A key kept for another person is deleted once the rollback answered, before its
    pass runs, by a write that keeps the head's `updated_at`, as a delete by id
    (`tombstone_cascade_by_ids`, a duplicate resolved) and a supersede
    (`supersede_duplicates`) write it. Fails when the pass writes the version as of the
    instant over that delete: no stamp tells such a write from an earlier rollback's."""
    from server.memory.store.lifecycle import superseded_behind

    world = _world(monkeypatch, hidden=True)
    stamped = datetime.now(UTC) - timedelta(hours=1)
    head = world.heads[_SHADOW, _HIDDEN].model_copy(update={"updated_at": stamped})
    world.heads[_SHADOW, _HIDDEN] = head
    await handler.handle_namespace_rollback(_input(dry_run=False))
    gone = datetime.now(UTC)
    over = (
        {"status": "tombstoned", "tombstoned_at": gone, "expires_at": None}
        if write == "tombstone-by-id"
        else superseded_behind(_ID, gone)
    )
    deleted = head.model_copy(update={"version": record_bound_ns(gone) + 1, **over})
    world.heads[_SHADOW, _HIDDEN] = deleted
    await _pass_done()
    left = world.heads[_SHADOW, _HIDDEN]
    assert (left.value, left.status, left.version) == (
        deleted.value,
        over["status"],
        deleted.version,
    )
    assert left == deleted


async def test_a_dry_run_counts_no_byte_of_the_hidden_head_of_a_key_it_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a/x` comes into the caller's reads: its version then is the caller's and its head
    is kept for another person, a short value or a long one. A dry run counts and samples
    it. Fails when what the request counts of its statements (the store parts of
    `Server-Timing`, the ledger row's statement columns) differs between the two: the read
    that judges whether the sample may name the key reads the head the caller does not
    read."""
    from server.observability.event_args import request_work_columns

    counted = []
    for size in (10, 10_000):
        world = _World(monkeypatch, _READS_MINE)
        world.changed(_SHADOW, "a/x", _MINE, now=_THEIRS)
        hidden = world.heads[_SHADOW, "a/x"].model_copy(update={"value": "x" * size})
        world.heads[_SHADOW, "a/x"] = hidden
        try:
            work = request_work.begin()
            out = await _rollback(dry_run=True)
            counted.append((request_work_columns(work), request_work.store_parts_withheld()))
        finally:
            request_work._current.set(None)
        assert [m["memory_key"] for m in _answer(out)["sample"]] == ["a/x"]
    assert counted[0] == counted[1]


async def test_the_pass_audits_what_it_wrote_under_labels_only_their_readers_are_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pass leaves no audit row of what it wrote, or one the caller, who
    does not read the row kept for another person, is served, or one a reader of both
    rows is not."""
    world = _world(monkeypatch, hidden=True)
    await _rollback(dry_run=False)
    caller, written = world.audited
    assert (written["reinstate"], written["remove"], written["apart"]) == (1, 0, True)
    assert (written["left"], written["completed"]) == (0, True)
    theirs = {"namespace": _SHADOW, "input_namespaces": list(_THEIRS[1]), "label_set_id": 2}
    assert [{k: e[k] for k in theirs} for e in written[audit_label.FIELD]] == [theirs]
    assert await _served(world.audited) == [caller]
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=_READS_BOTH))
    assert await _served(world.audited) == [caller, written]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("max_keys", [1, None], ids=["bound-of-one", "no-bound"])
async def test_a_key_that_goes_out_of_the_callers_reads_answers_as_one_created_since(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    dry_run: bool,
    max_keys: int | None,
) -> None:
    """The caller reads its own set alone. `a/x` holds a head of the caller's over a
    version kept for another person then, and `b/y`, the caller's, was created after the
    instant; the call names both. Fails when the answer (counts, `truncated`, the sample and
    its order), the audit rows the caller is served, the call's own audit row as stored
    (the labels of the rows it names), the reads the request counts, what the caller reads
    afterwards, the store parts of `Server-Timing`, the request's ledger row (its statement
    columns, and whether it keeps its arguments: `ARGS_WITHHELD`, `touched_labelled`) or
    the lines the call logs differ from those of a namespace where `a/x` was created since
    too: the difference tells that a version the caller may not read exists. The call
    tombstones both under their heads' labels, and an applied call withholds its
    statements either way."""
    from server.observability.event_args import request_work_columns

    keys = ["a/x", "b/y"]
    over: dict[str, Any] = {"memory_keys": keys} | ({"max_keys": max_keys} if max_keys else {})
    seen = []
    for one_row in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        if one_row:
            world.changed(_SHADOW, "a/x", _THEIRS, now=_MINE)
        else:
            world.changed(_SHADOW, "a/x", _MINE, born=True)
        world.changed(_SHADOW, "b/y", _MINE, born=True)
        caplog.clear()
        try:
            work = request_work.begin()
            with caplog.at_level(logging.INFO):
                out = await _rollback(dry_run=dry_run, **over)
            withheld = request_work.store_parts_withheld()
            ledger = (
                request_work_columns(work),
                request_work.args_withheld("o"),
                request_work.touched_labelled(),
            )
        finally:
            request_work._current.set(None)
        logged = [
            (r.name, r.getMessage())
            for r in caplog.records
            if "namespace.rollback" in r.getMessage()
        ]
        audited = _audit(await _served(world.audited))
        own = _audit([r for r in world.audited if not r.get("apart")])
        shown = [world.shown(k) for k in keys]
        seen.append((_answer(out), audited, own, world.counted(), shown, withheld, ledger, logged))
    assert seen[0] == seen[1]
    answer, _, own, _, shown, withheld, ledger, logged = seen[1]
    assert withheld is not dry_run
    sample = [m["memory_key"] for m in answer["sample"]]
    assert (answer["remove"], answer["truncated"], sample) == (
        (1, True, ["a/x"]) if max_keys else (2, False, keys)
    )
    if dry_run:
        assert (own, ledger, logged) == ([], ({}, False, False), [])
        return
    assert shown == [None, None if not max_keys else "b/y now"]
    # Every statement column left out, the arguments withheld, and the call's audit row
    # served only to a reader of the caller's set, which `a/x`'s row carries.
    assert ledger == ({STORE_PARTS_WITHHELD: "true"}, True, True)
    mine = {"namespace": _SHADOW, "label_set_id": 1, "input_namespaces": list(_MINE[1])}
    assert [[{k: e[k] for k in mine} for e in r[audit_label.FIELD]] for r in own] == [[mine]]
    assert logged == [
        (
            handler.__name__,
            f"namespace.rollback applied org=o ns=n reinstate=0 remove={answer['remove']}",
        )
    ]


async def test_the_rows_a_rollback_writes_serve_a_key_out_of_the_callers_reads_as_one_created_since(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a/x` holds a head of the caller's over a version kept for another person then, or
    was created after the instant under the caller's label. Fails when, once the call and
    its pass ran, the `memory.revision` rows the caller is served of the rows the rollback
    wrote, or what `memory.history` lists it of `a/x`, differ between the two: a version
    the caller does not read written over the head it reads is a row it is not served, and
    a head it does not read drops the key from its history, where the delete of a key
    created since is listed. Fails too when a reader of both sets is not listed every
    version of `a/x` there is."""
    seen = []
    for one_row in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        if one_row:
            world.changed(_SHADOW, "a/x", _THEIRS, now=_MINE)
        else:
            world.changed(_SHADOW, "a/x", _MINE, born=True)
        before = world.listed("a/x", _READS_MINE)
        out = await _rollback(dry_run=False)
        after = world.listed("a/x", _READS_MINE)
        seen.append((_answer(out), before, after, await world.revisions(_READS_MINE)))
    assert seen[0] == seen[1]
    _, before, after, revisions = seen[1]
    assert (before, after) == ([("a/x now", False)], [("a/x now", True), ("a/x now", False)])
    assert [(r["memory_key"], r["tombstoned"]) for r in revisions] == [("a/x", True)]
    assert world.listed("a/x", _READS_BOTH) == [
        ("a/x now", True),
        ("a/x now", False),
        ("a/x then", False),
    ]


async def test_an_admin_who_reads_the_version_then_returns_the_key_with_a_named_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a/x` holds a head of the caller's over a version kept for another person then; the
    caller's rollback tombstones it under the head's label. Fails when an admin who reads
    that version and not the head, rolling back to the same instant with the key named, is
    not answered the key coming into its reads, when its pass does not write that version
    back over the tombstone as the head it reads, or when a reader of both sets is not
    listed every version of `a/x` there is."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_SHADOW, "a/x", _THEIRS, now=_MINE)
    first = await _rollback(dry_run=False)
    assert (first.reinstate, first.remove, world.shown("a/x")) == (0, 1, None)
    theirs = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (2,)})
    assert world.listed("a/x", theirs) == []
    world.scope = theirs
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=theirs))
    out = await _rollback(dry_run=False, memory_keys=["a/x"])
    assert (out.reinstate, out.remove, world.shown("a/x")) == (1, 0, "a/x then")
    assert world.listed("a/x", theirs) == [("a/x then", False), ("a/x then", False)]
    assert world.listed("a/x", _READS_BOTH) == [
        ("a/x then", False),
        ("a/x now", True),
        ("a/x now", False),
        ("a/x then", False),
    ]


async def test_a_hidden_head_over_a_delete_the_caller_reads_then_changes_nothing_it_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a/x` holds a head kept for another person over a delete of the caller's set then:
    not a key the caller sees change, so the call counts nothing of it. Fails when the
    pass's write changes what `memory.history` lists the caller of `a/x` or serves it a
    `memory.revision` row, which would tell it that a head it does not read stood there,
    or when a reader of that head is not listed the key's delete."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
    world.changed(_SHADOW, "a/x", _MINE, now=_THEIRS)
    world.at[_SHADOW, "a/x"] = world.at[_SHADOW, "a/x"].model_copy(update={"tombstoned_at": _GONE})
    before = world.listed("a/x", _READS_MINE)
    out = await _rollback(dry_run=False)
    assert (out.reinstate, out.remove, out.skipped_already_gone) == (1, 0, 0)
    assert world.listed("a/x", _READS_MINE) == before == []
    assert [r["memory_key"] for r in await world.revisions(_READS_MINE)] == [f"{_PREFIX}mine"]
    theirs = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (2,)})
    assert world.listed("a/x", theirs) == [("a/x now", True), ("a/x now", False)]


async def test_a_named_key_that_comes_into_the_callers_reads_past_the_bound_labels_its_audit_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller reads its own set and a third. Of the named keys, `a/x`, the caller's, was
    created after the instant, and `c/z` holds a head kept for another person over a
    version of the third set then, so it comes into the caller's reads. Applied with a
    bound of one key, `c/z` falls past the read, and with none it is read. Fails when the
    call's stored audit row carries other labels with the bound than without it: a row
    that names `c/z` and counts it without its label is served to a reader of the
    namespace who does not read that version."""
    keys = ["a/x", "c/z"]
    stored = []
    for max_keys in (1, None):
        world = _World(monkeypatch, _READS_MINE_AND_OTHER)
        world.changed(_SHADOW, "a/x", _MINE, born=True)
        world.changed(_SHADOW, "c/z", _OTHER, now=_THEIRS)
        over = {"max_keys": max_keys} if max_keys else {}
        try:
            request_work.begin()
            out = await _rollback(dry_run=False, memory_keys=keys, **over)
        finally:
            request_work._current.set(None)
        assert (out.reinstate, out.remove, out.truncated) == (1, 1, False)
        (own,) = [r for r in world.audited if not r.get("apart")]
        stored.append(sorted(own[audit_label.FIELD], key=lambda e: e["label_set_id"]))
    assert stored[0] == stored[1]
    assert [(e["namespace"], e["label_set_id"]) for e in stored[1]] == [(_SHADOW, 1), (_SHADOW, 3)]


@pytest.mark.parametrize(
    "case",
    ["dry-run", "no-names", "none-past-the-bound"],
)
async def test_the_labels_of_named_keys_are_read_only_on_an_apply_that_leaves_some_past_the_bound(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """`a/x` is the caller's, created since, and `c/z` comes into its reads from a version
    of a third set it reads. Fails when the labels of named keys that come into the
    caller's reads are read on a dry run, on a call that names no key, or on one whose
    bound leaves no such key past it."""
    world = _World(monkeypatch, _READS_MINE_AND_OTHER)
    world.changed(_SHADOW, "a/x", _MINE, born=True)
    world.changed(_SHADOW, "c/z", _OTHER, now=_THEIRS)
    over: dict[str, Any] = {
        "dry-run": {"dry_run": True, "memory_keys": ["a/x", "c/z"], "max_keys": 1},
        "no-names": {"dry_run": False, "max_keys": 1},
        "none-past-the-bound": {"dry_run": False, "memory_keys": ["a/x", "c/z"]},
    }[case]
    out = await _rollback(**over)
    assert (out.reinstate, out.remove) == (1, 1)
    assert [what for what, _, _ in world.reads if what == "labels"] == []


async def test_the_labels_of_named_keys_are_read_once_on_an_apply_that_leaves_some_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The world of the case above, applied with both keys named and a bound of one, which
    leaves `c/z` past it. Fails when the labels of the named keys that come into the
    caller's reads are not read, or are read more than once."""
    world = _World(monkeypatch, _READS_MINE_AND_OTHER)
    world.changed(_SHADOW, "a/x", _MINE, born=True)
    world.changed(_SHADOW, "c/z", _OTHER, now=_THEIRS)
    await _rollback(dry_run=False, memory_keys=["a/x", "c/z"], max_keys=1)
    assert [(what, ns) for what, ns, _ in world.reads if what == "labels"] == [("labels", _SHADOW)]


async def test_the_callers_apply_logs_nothing_of_its_own(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The caller's apply of a plan of the shadow, one key written. Fails when it logs a
    line of its own: written per name, its counts would tell whether the shadow holds a key
    the pass writes after the answer. The call logs once, with the counts it answers."""
    world = _Applied(monkeypatch)
    world.versions["k", 200] = _row(_SHADOW, "k", 200, "k then", _MINE)
    world.heads["k"] = _row(_SHADOW, "k", 300, "k now", _MINE)
    plan = svc.RollbackPlan(
        reinstate=[svc.RollbackAction("a", "-", "-", "k", "reinstate", 300, 200)]
    )
    with caplog.at_level(logging.INFO, logger=memory_rollback.__name__):
        applied = await world.apply(plan, apart=False)
    assert applied.reinstated == 1
    assert "namespace.rollback" not in caplog.text


async def test_a_key_that_goes_out_of_the_callers_reads_past_the_bound_is_left_until_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`b/y`, the caller's, was created after the instant, and `c/z`, past it in key order,
    holds a head of the caller's over a version kept for another person then: a bound of one
    key, sent twice. Fails when the first call or its pass writes `c/z`, which the call
    did not count, so it leaves the caller's reads untold where a key created since stays
    in them, when the answers, the audit rows the caller is served and what it reads after
    each call differ from those of a namespace where `c/z` was created since too, or when
    the second call writes back over the caller's head the version it does not read."""
    keys = ["b/y", "c/z"]
    seen = []
    for one_row in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        world.changed(_SHADOW, "b/y", _MINE, born=True)
        if one_row:
            world.changed(_SHADOW, "c/z", _THEIRS, now=_MINE)
        else:
            world.changed(_SHADOW, "c/z", _MINE, born=True)
        calls = []
        for _ in range(2):
            out = await _rollback(dry_run=False, max_keys=1)
            calls.append((_answer(out), [world.shown(k) for k in keys]))
        seen.append((calls, _audit(await _served(world.audited))))
    assert seen[0] == seen[1]
    (first, after_first), (second, after_second) = seen[1][0]
    assert (first["remove"], first["truncated"], after_first) == (1, True, [None, "c/z now"])
    assert (second["remove"], second["truncated"], after_second) == (1, False, [None, None])
    # The second call tombstoned `c/z` under its head's label once it counted it.
    head = world.heads[_SHADOW, "c/z"]
    assert (head.value, head.label_set_id, bool(head.tombstoned_at)) == ("c/z now", 1, True)


async def test_the_namespace_filling_the_bound_leaves_the_keys_that_come_back_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key of the namespace fills a bound of one key, and two keys of the shadow come
    back into the caller's reads. Fails when the shadow's read, left no place, counts none
    of them, so neither the answer nor the audit row the caller is served counts the keys
    the pass writes, and no later call counts them either."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_NS, "e/plain")
    back = [f"{_PREFIX}back{i}" for i in range(2)]
    for key in back:
        world.changed(_SHADOW, key, _MINE, now=_THEIRS)
    planned = await _rollback(dry_run=True, max_keys=1)
    assert (planned.reinstate, planned.truncated) == (3, False)
    out = await _rollback(dry_run=False, max_keys=1)
    assert _answer(out) == _answer(planned) | {"dry_run": False, "applied": True}
    assert [a["reinstate"] for a in await _served(world.audited)] == [3]
    assert [world.shown(k) for k in back] == [f"{k} then" for k in back]


async def test_one_pass_of_a_namespace_runs_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two applied rollbacks of the namespace, the first pass held in its read. Fails when
    the second pass reads before the first ended, so resends of a rollback pile up passes
    over the whole shadow, or when the lease that keeps them apart, on every replica, is
    not the namespace's."""
    world = _world(monkeypatch, hidden=True)
    release, started = _hold_first_pass(monkeypatch)
    await handler.handle_namespace_rollback(_input(dry_run=False))
    await handler.handle_namespace_rollback(_input(dry_run=False))
    for _ in range(20):
        await asyncio.sleep(0)
    assert started == [0]
    release.set()
    await _pass_done()
    assert started == [0, 1]
    name = 'namespace-rollback-pass:["o", "n"]'
    assert world.leased == [name, name]
    assert world.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} then"


def _hold_first_pass(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, list[int]]:
    """Hold the first pass in its first read until the event is set; the list counts the
    pass reads that started."""
    reads = store.rollback_change_rows
    release = asyncio.Event()
    started: list[int] = []

    async def _first_held(*a: Any, terms: Any = None, **k: Any) -> list[dict[str, Any]]:
        if terms is not None and terms.unread:
            started.append(len(started))
            if len(started) == 1:
                await release.wait()
        return await reads(*a, terms=terms, **k)

    monkeypatch.setattr(store, "rollback_change_rows", _first_held)
    return release, started


@pytest.mark.parametrize("first", ["earlier", "later"], ids=["earlier-first", "later-first"])
async def test_two_rollbacks_whose_passes_meet(monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    """Two applied rollbacks of the namespace made two seconds apart, one to an instant and
    the other to a later instant, the first call's pass held in its read until the second
    call answered, so the passes run in the order of the calls. Of the keys kept for
    another person, `h/both` changed after each instant and `h/kept` only between them.
    When the later call's pass runs first, fails when either key is not left at its
    version as of the later instant: the earlier one's pass, run second, writes its own
    instant back over a key the later one's left as it was. When the earlier call's pass
    runs first, both keys are in the page it was writing when the later call's pass was
    spawned, so it writes them after the later call was made, and the later one's pass
    leaves them as it leaves every head written since its call: fails when that pass
    writes over them, or when the later rollback sent again once the earlier pass ended
    does not return them to the later instant."""
    world = _World(monkeypatch, _READS_MINE)
    # A key of the namespace, so the history holds a version the caller reads.
    world.changed(_NS, "e/plain")
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    t1, t2 = start, start + timedelta(minutes=10)

    def version(at: datetime) -> int:
        return record_bound_ns(at - timedelta(minutes=1))

    for key in ("h/both", "h/kept"):
        world.history[_SHADOW, key] = [
            _row(_SHADOW, key, version(t), f"{key[2:]} t{i}", _THEIRS)
            for i, t in ((1, t1), (2, t2))
        ]
    world.heads[_SHADOW, "h/both"] = _row(
        _SHADOW, "h/both", version(t2 + timedelta(minutes=2)), "both now", _THEIRS
    )
    world.heads[_SHADOW, "h/kept"] = world.history[_SHADOW, "h/kept"][-1]
    made = start + timedelta(minutes=30)
    calls = [(t1, made), (t2, made + timedelta(seconds=2))]
    if first == "later":
        calls.reverse()
    clock: list[datetime] = []

    class _Now(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return clock[-1]

    monkeypatch.setattr(handler, "datetime", _Now)
    release, started = _hold_first_pass(monkeypatch)
    for as_of, at in calls:
        clock.append(at)
        await handler.handle_namespace_rollback(
            NamespaceRollbackInput(org="o", namespace=_NS, as_of=as_of, dry_run=False)
        )
        for _ in range(20):
            await asyncio.sleep(0)
    assert started == [0]
    # The held pass writes once both calls answered.
    world.clock = made + timedelta(seconds=3)
    release.set()
    await _pass_done()

    def stand() -> list[Any]:
        return [world.heads[_SHADOW, k].value for k in ("h/both", "h/kept")]

    passes = [keys for ns, keys, counted in world.applied if ns == _SHADOW and not counted]
    if first == "later":
        assert (stand(), passes) == (["both t2", "kept t2"], [["h/both"]])
        return
    assert (stand(), passes) == (["both t1", "kept t1"], [["h/both", "h/kept"]])
    clock.append(made + timedelta(seconds=10))
    await _rollback(as_of=t2, dry_run=False)
    assert stand() == ["both t2", "kept t2"]


class _Calls:
    """Rollbacks of the namespace to two instants, `t1` and the later `t2`, each made at the
    instant `send` is given, over three keys kept for another person that changed after
    both, which the pass reads one key a page; the first pass is held in its first page's
    read until `release`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world = _World(monkeypatch, _READS_MINE)
        # A key of the namespace, so the history holds a version the caller reads.
        world.changed(_NS, "e/plain")
        start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
        self.t1, self.t2 = start, start + timedelta(minutes=10)
        self.made = start + timedelta(minutes=30)
        self.keys = ["h/1", "h/2", "h/3"]
        for key in self.keys:
            world.history[_SHADOW, key] = [
                _row(_SHADOW, key, record_bound_ns(t - timedelta(minutes=1)), f"{key} {i}", _THEIRS)
                for i, t in (("t1", self.t1), ("t2", self.t2))
            ]
            world.heads[_SHADOW, key] = _row(
                _SHADOW, key, record_bound_ns(self.t2 + timedelta(minutes=2)), "now", _THEIRS
            )
        self.clock: list[datetime] = []
        clock = self.clock

        class _Now(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> Any:
                return clock[-1]

        monkeypatch.setattr(handler, "datetime", _Now)
        monkeypatch.setattr(memory_rollback, "_PAGE", 1)
        self.release, self.started = _hold_first_pass(monkeypatch)

    async def send(self, as_of: datetime, at: datetime, **over: Any) -> None:
        """A rollback to `as_of` made at `at`, answered, its pass spawned."""
        self.clock.append(at)
        await handler.handle_namespace_rollback(_input(as_of=as_of, dry_run=False, **over))
        for _ in range(20):
            await asyncio.sleep(0)

    def stand(self) -> list[str]:
        return [str(self.world.heads[_SHADOW, k].value) for k in self.keys]


async def test_an_earlier_pass_stops_at_the_next_page_once_a_later_pass_is_spawned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback to `t1`, its pass held in its first page, then one to `t2`, whose pass
    takes the mark as it is spawned. Fails when the earlier pass writes past the page it
    was writing, so the keys of its later pages stay at `t1` after the later pass left
    them as written since its call, or when the later pass writes over the key of that
    page, or the later rollback sent again once the passes ended does not return it."""
    calls = _Calls(monkeypatch)
    await calls.send(calls.t1, calls.made)
    await calls.send(calls.t2, calls.made + timedelta(seconds=2))
    assert calls.started == [0]
    # The held pass writes once both calls answered.
    calls.world.clock = calls.made + timedelta(seconds=3)
    calls.release.set()
    await _pass_done()
    assert calls.stand() == ["h/1 t1", "h/2 t2", "h/3 t2"]
    await calls.send(calls.t2, calls.made + timedelta(seconds=10))
    await _pass_done()
    assert calls.stand() == ["h/1 t2", "h/2 t2", "h/3 t2"]


async def test_a_rollback_sent_again_while_an_earlier_pass_runs_is_left_one_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback to `t1`, its pass held in its first page, then one to `t2`, sent again
    while that pass still runs. Fails when the earlier pass writes past the page it was
    writing when the rollback was sent again, so a resend made while it runs leaves more
    than that page at `t1`, when the first pass of the rollback to `t2`, which the resend's
    pass took the mark from, writes anything, or when the resend's pass writes over the key
    of that page."""
    calls = _Calls(monkeypatch)
    await calls.send(calls.t1, calls.made)
    await calls.send(calls.t2, calls.made + timedelta(seconds=2))
    await calls.send(calls.t2, calls.made + timedelta(seconds=3))
    assert calls.started == [0]
    calls.world.clock = calls.made + timedelta(seconds=4)
    calls.release.set()
    await _pass_done()
    assert calls.stand() == ["h/1 t1", "h/2 t2", "h/3 t2"]
    # Each page one key: the earlier pass's one page, and the resend's two.
    written = [keys for ns, keys, counted in calls.world.applied if ns == _SHADOW and not counted]
    assert written == [["h/1"], ["h/2"], ["h/3"]]


async def test_an_earlier_pass_a_later_pass_stops_audits_it_as_not_completed_and_logs_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A rollback to `t1`, its pass held in its first page, then one to `t2`. Fails when
    the earlier pass, which the later one stops after its first page, audits what it
    wrote as completed or does not count the key it wrote, or does not log its stop
    exactly once."""
    calls = _Calls(monkeypatch)
    with caplog.at_level(logging.INFO, logger=memory_rollback.__name__):
        await calls.send(calls.t1, calls.made)
        await calls.send(calls.t2, calls.made + timedelta(seconds=2))
        calls.world.clock = calls.made + timedelta(seconds=3)
        calls.release.set()
        await _pass_done()
    written = [a for a in calls.world.audited if a.get("apart")]
    assert sorted((a["reinstate"], a["completed"]) for a in written) == [(1, False), (2, True)]
    stopped = "stopped: the pass of a later rollback of the whole namespace was spawned"
    assert caplog.text.count(stopped) == 1


async def test_a_later_rollback_of_named_keys_stops_no_earlier_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback of the whole namespace to `t1`, its pass held in its first page, then
    one to `t2` that names `h/1`. Fails when the later call's pass, which writes `h/1`
    alone, stops the earlier pass or refuses it, so `h/2` and `h/3`, which the earlier
    call counted, are never written; or when the later pass writes over `h/1`, which the
    earlier pass wrote after the later call was made; or when the later rollback sent
    again once the passes ended does not return `h/1` to `t2`."""
    calls = _Calls(monkeypatch)
    await calls.send(calls.t1, calls.made)
    await calls.send(calls.t2, calls.made + timedelta(seconds=2), memory_keys=["h/1"])
    calls.world.clock = calls.made + timedelta(seconds=3)
    calls.release.set()
    await _pass_done()
    assert calls.stand() == ["h/1 t1", "h/2 t1", "h/3 t1"]
    await calls.send(calls.t2, calls.made + timedelta(seconds=10), memory_keys=["h/1"])
    await _pass_done()
    assert calls.stand() == ["h/1 t2", "h/2 t1", "h/3 t1"]


async def test_a_take_whose_wait_ends_on_an_earlier_live_mark_takes_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three passes spawned within a second, of calls made at `early`, `middle` and
    `late`: the late pass's take waits on a live mark, which the early pass takes over
    meanwhile, so its wait ends on the early call's live mark. Fails when the late pass
    goes on without the mark, so the middle pass, spawned next, takes the early call's
    mark over and writes, or when the late pass, once the mark is free, does not take
    it."""
    early, middle, late = 100, 200, 300
    mark = {"holder": f"{early} early"}
    takes: list[str] = []

    async def _take(name: str, *, holder: str, may_take_over: Any, **_k: Any) -> object:
        takes.append(holder)
        if len(takes) == 1:
            # The wait ends while the early call's mark is still live.
            raise leases.LeaseBusy(name, mark["holder"])
        if not await may_take_over(mark["holder"]):
            raise leases.LeaseBusy(name, mark["holder"])
        mark["holder"] = holder
        return object()

    monkeypatch.setattr(leases, "take", _take)
    assert await memory_rollback._newest("o", _NS, late) is True
    assert mark["holder"].split(" ")[0] == str(late)
    assert await memory_rollback._newest("o", _NS, middle) is False


async def test_a_take_whose_wait_ends_on_no_mark_takes_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass's take finds the mark held through its wait, and its last read finds none:
    the holder let it go or the keeper sweep deleted it. Fails when the pass goes on
    without the mark, so a pass of an earlier call spawned next takes it and writes."""
    mark: dict[str, str] = {}
    takes: list[str] = []

    async def _take(name: str, *, holder: str, may_take_over: Any, **_k: Any) -> object:
        takes.append(holder)
        if len(takes) == 1:
            raise leases.LeaseBusy(name, None)
        if mark and not await may_take_over(mark["holder"]):
            raise leases.LeaseBusy(name, mark["holder"])
        mark["holder"] = holder
        return object()

    monkeypatch.setattr(leases, "take", _take)
    assert await memory_rollback._newest("o", _NS, 300) is True
    assert mark["holder"].split(" ")[0] == "300"
    assert await memory_rollback._newest("o", _NS, 200) is False


async def test_a_take_whose_wait_ends_on_its_own_calls_mark_counts_as_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store too slow to confirm a takeover within the mark's TTL reads the pass's own
    row stale and answers the take as busy, naming the pass's own holder. Fails when the
    pass takes again, which meets the same delay, so it never starts while the store is
    slow, or when it answers as overtaken."""
    takes: list[str] = []

    async def _take(name: str, *, holder: str, **_k: Any) -> object:
        takes.append(holder)
        if len(takes) > 1:
            raise AssertionError("the mark was taken again")
        raise leases.LeaseBusy(name, holder)

    monkeypatch.setattr(leases, "take", _take)
    assert await memory_rollback._newest("o", _NS, 300) is True
    assert len(takes) == 1


async def test_a_pass_of_named_keys_a_later_whole_calls_pass_came_before_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A rollback of the whole namespace to `t2`, its pass ended, then one to `t1` made
    before it that names `h/1`, whose head already stands as of `t2`, so the later pass
    left it. Fails when the earlier call's pass, spawned after the later call's took the
    mark, writes `h/1` back to `t1`, does not log once that it wrote nothing, or leaves no
    audit row that says it did not complete, served to no reader."""
    calls = _Calls(monkeypatch)
    calls.world.heads[_SHADOW, "h/1"] = calls.world.history[_SHADOW, "h/1"][-1]
    await calls.send(calls.t2, calls.made + timedelta(seconds=2))
    calls.world.clock = calls.made + timedelta(seconds=3)
    calls.release.set()
    await _pass_done()
    with caplog.at_level(logging.INFO, logger=memory_rollback.__name__):
        await calls.send(calls.t1, calls.made, memory_keys=["h/1"])
        await _pass_done()
    assert calls.stand() == ["h/1 t2", "h/2 t2", "h/3 t2"]
    written = [keys for ns, keys, counted in calls.world.applied if ns == _SHADOW and not counted]
    assert written == [["h/2"], ["h/3"]]
    nothing = "wrote nothing: the pass of a later rollback of the whole namespace"
    assert caplog.text.count(nothing) == 1
    last = [a for a in calls.world.audited if a.get("apart")][-1]
    assert (last["reinstate"], last["remove"], last["completed"], last[audit_label.FIELD]) == (
        0,
        0,
        False,
        [audit_label.unread_entry(_NS)],
    )


async def test_a_mark_read_the_store_does_not_answer_is_asked_again_and_one_refused_ends_the_pass(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The read of the mark before the first page fails twice, then answers; and in a
    second world it is refused for its arguments. Fails when the pass ends on a read the
    store did not answer, so the key kept for another person stays unwritten, or asks
    again without logging each failure; or when it asks a refused read again, which fails
    alike and would hold the namespace's pass lease for as long as it asks."""
    world = _world(monkeypatch, hidden=True)
    monkeypatch.setattr(memory_rollback, "_RETRY_S", (0.0, 0.0))
    reads: list[str] = []
    down = [RuntimeError("connection reset"), RuntimeError("connection reset")]

    async def _down_twice(name: str, **_k: object) -> leases.HolderRow | None:
        reads.append(name)
        if down:
            raise down.pop()
        return None

    monkeypatch.setattr(leases, "holder_row", _down_twice)
    with caplog.at_level(logging.WARNING, logger=memory_rollback.__name__):
        await _rollback(dry_run=False)
    assert world.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} then"
    assert (len(reads), caplog.text.count("asked again in")) == (3, 2)

    refused = _world(monkeypatch, hidden=True)
    reads.clear()

    async def _refused(name: str, **_k: object) -> leases.HolderRow | None:
        reads.append(name)
        raise ValidationError("a lease name holds a NUL character")

    monkeypatch.setattr(leases, "holder_row", _refused)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=memory_rollback.__name__):
        await handler.handle_namespace_rollback(_input(dry_run=False))
        # Asked again, a refused read would hold the pass, and its lease, for good.
        await asyncio.wait_for(_pass_done(), timeout=5)
    assert refused.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} now"
    assert (len(reads), caplog.text.count("asked again in")) == (1, 0)
    assert "left keys of o/n as they were" in caplog.text


async def test_a_pass_the_lease_store_does_not_answer_asks_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The lease store does not answer the pass's first take. Fails when the pass ends
    there, so the key kept for another person stays unwritten and nothing says so, or when
    it asks again without logging the failure."""
    world = _world(monkeypatch, hidden=True)
    monkeypatch.setattr(memory_rollback, "_RETRY_S", (0.0, 0.0))
    lease = leases.cluster_lease
    down = [leases.LeaseUnavailable("the lease store did not answer")]

    @contextlib.asynccontextmanager
    async def _down_once(name: str, **k: Any) -> AsyncIterator[None]:
        if down:
            raise down.pop()
        async with lease(name, **k):
            yield

    monkeypatch.setattr(leases, "cluster_lease", _down_once)
    with caplog.at_level(logging.WARNING, logger=memory_rollback.__name__):
        await _rollback(dry_run=False)
    assert world.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} then"
    assert "the lease store did not answer, asked again" in caplog.text


async def test_a_pass_over_named_keys_reads_them_a_range_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five named keys kept for another person, and pages of two heads. Fails when a page of
    the pass over named keys has no end, so each page reads every named row past its start
    again, or when a key is left."""
    world = _World(monkeypatch, _READS_MINE)
    world.changed(_NS, "e/plain")
    keys = [f"h/{i}" for i in range(5)]
    for key in keys:
        world.changed(_SHADOW, key, _THEIRS)
    monkeypatch.setattr(memory_rollback, "_PAGE", 2)
    reads = store.rollback_change_rows
    pages: list[svc.Page] = []

    async def _paged(*a: Any, page: svc.Page | None = None, **k: Any) -> list[dict[str, Any]]:
        if page is not None:
            pages.append(page)
        return await reads(*a, page=page, **k)

    monkeypatch.setattr(store, "rollback_change_rows", _paged)
    await _rollback(dry_run=False, memory_keys=keys)
    assert [None if p.upto is None else p.upto[-1] for p in pages] == ["h/1", "h/3", None]
    assert [world.heads[_SHADOW, k].value for k in keys] == [f"{k} then" for k in keys]


class _Applied:
    """`apply_rollback` over a shadow's heads and versions as the store reads them, with
    the rows it inserts and the pattern hits it counts."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        import server.embedding as embedding

        self.versions: dict[tuple[str, int], Any] = {}
        self.heads: dict[str, Any] = {}
        self.inserted: list[dict[str, Any]] = []
        self.hits = AsyncMock()
        test = self

        async def _versions(org: str, ns: str, pairs: list, **_k: object) -> list:
            return [test.versions[p] for p in pairs if p in test.versions]

        async def _heads(keys: list, **_k: object) -> dict:
            return {k: test.heads[k[-1]] for k in keys if k[-1] in test.heads}

        async def _nothing(*_a: object, **_k: object) -> None:
            return None

        async def _no_marks(*_a: object, **_k: object) -> dict:
            return {}

        async def _refused(*_a: object, **_k: object) -> None:
            raise AssertionError("a row the caller is not told of is refused")

        class _CH:
            async def query_all(self, sql: str, params: dict | None = None, **_: object) -> list:
                keys = (params or {}).get("keys", [])
                # A read of heads notes none of their labels, as the store's does not.
                with audit_label.unnoted():
                    heads = (await _heads(keys)).values()
                    return [store.build_memory_version_row(h) for h in heads]

            async def insert(self, table: str, rows: list[dict], **_: object) -> None:
                test.inserted.extend(rows)

        self.ch = _CH()
        monkeypatch.setattr(store, "fetch_version_rows", _versions)
        monkeypatch.setattr(store, "memory_rows_by_identity_keys", _heads)
        monkeypatch.setattr(store, "insert_embedding_rows", _nothing)
        monkeypatch.setattr(store, "conflict_marks", _no_marks)
        monkeypatch.setattr(embedding, "get_embedder", lambda: SimpleNamespace(model_name="m"))
        monkeypatch.setattr(blacklist_guard, "enforce_rows", _refused)
        monkeypatch.setattr(blacklist_guard, "note_hit", self.hits)
        monkeypatch.setattr(
            blacklist_guard,
            "find_match",
            AsyncMock(side_effect=lambda **kw: _HIT if "refused" in kw["value"] else None),
        )

    async def apply(self, plan: Any, *, apart: bool = True) -> Any:
        applied = memory_rollback.Applied(labels=[])
        await memory_rollback.apply_rollback(
            "o",
            _SHADOW,
            plan,
            applied_at=datetime(2026, 2, 1),
            ch=self.ch,
            applied=applied,
            checked=memory_rollback.Checked({}, 0),
            apart=apart,
        )
        return applied


_HIT = blacklist_guard.BlacklistPattern("p-1", "o", _NS, "refused", "substring", "org", "no")


async def test_the_pass_writes_a_key_only_over_the_head_it_planned_from(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The pass's apply of a page: a key written since its plan, one born since and
    deleted again, one whose head a blacklist sweep deleted and whose version then a
    pattern matches, and one unchanged. Fails when a key is written over a head other
    than the one its plan read, when the swept key's match counts a hit, refuses or stops
    the batch, is not counted as left, when the labels it wrote and wrote over are not kept
    for its audit row, or when it logs how many keys it wrote."""
    world = _Applied(monkeypatch)
    plan = svc.RollbackPlan()
    for key, head, then in (
        ("kept", 300, _MINE),
        ("moved", 301, _MINE),
        ("swept", 300, _MINE),
    ):
        value = "refused text" if key == "swept" else f"{key} then"
        world.versions[key, 200] = _row(_SHADOW, key, 200, value, then)
        world.heads[key] = _row(_SHADOW, key, head, f"{key} now", _THEIRS)
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 300, 200))
    world.heads["swept"] = world.heads["swept"].model_copy(
        update={"tombstoned_at": _GONE, "expire_reason": "blacklist.sweep:p-1"}
    )
    world.heads["born"] = _row(_SHADOW, "born", 301, "born since", _THEIRS)
    plan.remove.append(svc.RollbackAction("a", "-", "-", "born", "remove", 300, 0))
    with caplog.at_level(logging.INFO, logger=memory_rollback.__name__):
        applied = await world.apply(plan)
    assert [(r["memory_key"], json.loads(r["value"])) for r in world.inserted] == [
        ("kept", "kept then")
    ]
    assert (applied.reinstated, applied.removed, applied.left) == (1, 0, 1)
    assert "namespace.rollback" not in caplog.text
    assert not world.hits.await_count
    assert sorted(e["label_set_id"] for e in applied.labels or []) == [1, 2]


async def test_the_calls_removes_of_the_shadow_leave_a_head_written_since_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call's apply of the shadow's removes: a key created after the instant and one
    whose version then the caller does not read, each with a head written since the plan
    under a label the caller does not read, and a key whose head is the one the plan read.
    Fails when either of the first two is tombstoned, when the labels the request notes
    for the call's audit row (`request_work.row_labels`) take that head's label, or when
    the answer does not count them as gone already."""
    from server.identity.api.models import NamespaceRollbackOutput

    world = _Applied(monkeypatch)
    plan = svc.RollbackPlan()
    for key, head in (("born", 301), ("out", 301), ("kept", 300)):
        label = _THEIRS if head == 301 else _MINE
        world.heads[key] = _row(_SHADOW, key, head, f"{key} now", label)
        plan.remove.append(svc.RollbackAction("a", "-", "-", key, "remove", 300, 0))
    try:
        request_work.begin()
        applied = await world.apply(plan, apart=False)
        noted = request_work.row_labels() or {}
    finally:
        request_work._current.set(None)
    assert [(r["memory_key"], r["tombstoned_at"]) for r in world.inserted] == [
        ("kept", datetime(2026, 2, 1))
    ]
    assert (applied.removed, applied.remove_protected) == (1, 0)
    assert {e["label_set_id"] for entries in noted.values() for e in entries} == {1}
    out = NamespaceRollbackOutput(
        dry_run=False, as_of=datetime(2026, 1, 3), version_at=0, reinstate=0, remove=3
    )
    handler._count_applied(out, applied, seen_reinstate=0, applied_at=datetime(2026, 2, 1))
    assert (out.remove, out.skipped_already_gone) == (1, 2)


# The label of a head written since the plan: one the caller does not read, and its own.
_SINCE = pytest.mark.parametrize("since", [_THEIRS, _MINE], ids=["theirs", "mine"])


@_SINCE
async def test_the_calls_reinstates_of_the_shadow_leave_a_head_written_since_the_plan(
    monkeypatch: pytest.MonkeyPatch, since: Any
) -> None:
    """The call's apply of the shadow's reinstates, each key going back to a version then
    the caller reads: one whose head was written since the plan, under a label the caller
    does not read or under its own, and one whose head is the one the plan read. Fails
    when the first is written over, when the labels the request notes for the call's audit
    row (`request_work.row_labels`) take that head's label, when the answer does not count
    it as gone already, or when any of it depends on that head's label."""
    from server.identity.api.models import NamespaceRollbackOutput

    world = _Applied(monkeypatch)
    plan = svc.RollbackPlan()
    for key, head in (("moved", 301), ("kept", 300)):
        label = since if head == 301 else _OTHER
        world.versions[key, 200] = _row(_SHADOW, key, 200, f"{key} then", _OTHER)
        world.heads[key] = _row(_SHADOW, key, head, f"{key} now", label)
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 300, 200))
    try:
        request_work.begin()
        applied = await world.apply(plan, apart=False)
        noted = request_work.row_labels() or {}
    finally:
        request_work._current.set(None)
    assert [(r["memory_key"], json.loads(r["value"])) for r in world.inserted] == [
        ("kept", "kept then")
    ]
    assert (applied.reinstated, applied.reinstate_protected) == (1, 0)
    assert {e["label_set_id"] for entries in noted.values() for e in entries} == {3}
    out = NamespaceRollbackOutput(
        dry_run=False, as_of=datetime(2026, 1, 3), version_at=0, reinstate=2, remove=0
    )
    handler._count_applied(out, applied, seen_reinstate=0, applied_at=datetime(2026, 2, 1))
    assert (out.reinstate, out.skipped_already_gone, out.skipped_no_head) == (1, 1, 0)


@_SINCE
async def test_the_checks_before_the_writes_do_not_judge_a_shadow_key_by_a_head_written_since(
    monkeypatch: pytest.MonkeyPatch, since: Any
) -> None:
    """The checks before the first write of the call's reinstates of the shadow, under a
    required suite that holds every text, each key going back to a version then the caller
    reads: one whose head was written since the plan, under a label the caller does not
    read or under its own, with another text, and one whose head is the one the plan read.
    Fails when the suite's hold, the blacklist and the deletion checks judge the first,
    whose head the apply leaves, or when the refusal counts it as a row the caller does not
    read."""
    world = _World(monkeypatch, _READS_MINE)
    world.required = True
    checked_rows: list[str] = []

    async def _enforce(rows: Iterable[dict], **_k: object) -> dict:
        checked_rows.extend(r["memory_key"] for r in rows)
        return {}

    async def _not_forgotten(ch: object, items: list, rows: list) -> tuple[list, list]:
        checked_rows.extend(r["memory_key"] for r in rows)
        return list(items), []

    monkeypatch.setattr(blacklist_guard, "enforce_rows", _enforce)
    monkeypatch.setattr(memory_rollback.refusals, "without_forgotten", _not_forgotten)
    plan = svc.RollbackPlan()
    for key, head in ((f"{_PREFIX}moved", 301), (f"{_PREFIX}kept", 300)):
        world.at[_SHADOW, key] = _row(_SHADOW, key, 200, f"{key} then", _MINE)
        label = since if head == 301 else _MINE
        world.heads[_SHADOW, key] = _row(_SHADOW, key, head, f"{key} now", label)
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 300, 200))
    held = await memory_rollback.held_by_suite("o", _SHADOW, plan, ch=object())
    assert [h.memory_key for h in held] == [f"{_PREFIX}kept"]
    checked = await memory_rollback.refuse_before_writes(
        "o", [(_NS, svc.RollbackPlan()), (_SHADOW, plan)], applied_at=datetime(2026, 2, 1), ch=None
    )
    assert checked_rows == [f"{_PREFIX}kept", f"{_PREFIX}kept"]
    assert checked.unread == frozenset()


@_SINCE
async def test_an_answer_names_no_shadow_key_whose_head_was_written_since_the_plan(
    monkeypatch: pytest.MonkeyPatch, since: Any
) -> None:
    """The keys of the shadow an answer may name (`sample`, `held`) among moves whose head
    and version then the caller reads: a key to reinstate and a key to remove, each with a
    head written since the plan, under a label the caller does not read or under its own,
    and each with the head the plan read. Fails when either key written since is named, so
    whether it is depends on that head's label."""
    world = _World(monkeypatch, _READS_MINE)
    actions = []
    for key, action, head in (
        ("back/moved", "reinstate", 301),
        ("back/kept", "reinstate", 300),
        ("gone/moved", "remove", 301),
        ("gone/kept", "remove", 300),
    ):
        then = 200 if action == "reinstate" else 0
        if then:
            world.at[_SHADOW, key] = _row(_SHADOW, key, then, f"{key} then", _MINE)
        label = since if head == 301 else _MINE
        world.heads[_SHADOW, key] = _row(_SHADOW, key, head, f"{key} now", label)
        actions.append(svc.RollbackAction("a", "-", "-", key, action, 300, then))
    named = await memory_rollback.readable("o", _SHADOW, actions, ch=object())
    assert [a.memory_key for a in named] == ["back/kept", "gone/kept"]


async def test_a_suite_hold_reads_the_shadow_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run's suite hold over the shadow's reinstates, one key with a head written
    since the plan under a label the caller does not read, and the hold over the
    namespace's. Fails when a read of the shadow's versions, heads or suite results counts
    in the request's statements, or runs without the op's name, or when the namespace's
    reads stop counting."""
    world = _World(monkeypatch, _READS_MINE)
    world.required = True
    plans = {name: svc.RollbackPlan() for name in (_NS, _SHADOW)}
    for name, key, head in (
        (_SHADOW, f"{_PREFIX}moved", 301),
        (_SHADOW, f"{_PREFIX}kept", 300),
        (_NS, f"{_PREFIX}own", 300),
    ):
        label = None if name == _NS else _MINE
        world.at[name, key] = _row(name, key, 200, f"{key} then", label)
        label = _THEIRS if head == 301 else label
        world.heads[name, key] = _row(name, key, head, f"{key} now", label)
        plans[name].reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 300, 200))
    for name, plan in plans.items():
        held = await memory_rollback.held_by_suite("o", name, plan, ch=object())
        assert len(held) == 1
    assert [what for what, ns in world.counted() if ns == _SHADOW] == []
    assert {what for what, ns in world.counted() if ns == _NS} >= {"versions", "heads"}
    assert world.named and all(world.named)


@_SINCE
@pytest.mark.parametrize("check", ["suite", "pattern", "deletion"])
async def test_the_pass_leaves_uncounted_a_key_whose_head_was_written_since_its_page(
    monkeypatch: pytest.MonkeyPatch, since: Any, check: str
) -> None:
    """The pass's checks of a page under a required suite that holds every text, a
    blacklist pattern that matches every value or a deletion that refuses every value: a
    key whose head was written since the page read it, under a label the caller does not
    read or under its own, and a key whose head is the one the page read. Fails when the
    checks leave the first, which the apply leaves as written since, counting it under
    `left` or keeping its labels for the pass's audit row, or when they do not leave the
    second."""
    world = _World(monkeypatch, _READS_MINE)
    world.required = check == "suite"

    async def _forgotten(ch: object, items: list, rows: list) -> tuple[list, list]:
        return ([], list(rows)) if check == "deletion" else (list(items), [])

    async def _matched(rows: list, **_k: object) -> list:
        return list(rows) if check == "pattern" else []

    monkeypatch.setattr(memory_rollback.refusals, "without_forgotten", _forgotten)
    monkeypatch.setattr(blacklist_guard, "matched_rows", _matched)
    plan = svc.RollbackPlan()
    for key, head in ((f"{_PREFIX}moved", 301), (f"{_PREFIX}kept", 300)):
        world.at[_SHADOW, key] = _row(_SHADOW, key, 200, f"{key} then", _OTHER)
        label = since if head == 301 else _OTHER
        world.heads[_SHADOW, key] = _row(_SHADOW, key, head, f"{key} now", label)
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 300, 200))
    applied = memory_rollback.Applied(labels=[])
    unrefused, _ = await memory_rollback._unrefused(
        "o", _SHADOW, plan, applied_at=datetime(2026, 2, 1), applied=applied, ch=object()
    )
    assert [a.memory_key for a in unrefused] == [f"{_PREFIX}moved"]
    assert applied.left == 1
    assert [e["label_set_id"] for e in applied.labels or []] == [3]


def _two_keys(world: Any, action: str) -> Any:
    """A plan of the shadow that moves `raced` and then `later` (`action`), each over a head
    of the caller's at version 300 and back to a version then at 200."""
    plan = svc.RollbackPlan()
    moves = plan.reinstate if action == "reinstate" else plan.remove
    for key in ("raced", "later"):
        world.versions[key, 200] = _row(_SHADOW, key, 200, f"{key} then", _MINE)
        world.heads[key] = _row(_SHADOW, key, 300, f"{key} now", _MINE)
        moves.append(svc.RollbackAction("a", "-", "-", key, action, 300, 200))
    return plan


@_SINCE
@pytest.mark.parametrize("apart", [False, True], ids=["call", "pass"])
@pytest.mark.parametrize("action", ["reinstate", "remove"])
async def test_a_shadow_head_written_between_the_applys_read_and_its_write_is_left(
    monkeypatch: pytest.MonkeyPatch, since: Any, apart: bool, action: str
) -> None:
    """The apply, of the call or of the pass, of two batches of the shadow to reinstate or
    to remove: the first key's head is written, under a label the caller does not read or
    under its own, after the batch read it and before the write's fenced check. Fails when
    ClickHouse writes over that head, when the batch or the batches after it fail rather
    than reading the heads again, which leaves that key, or when the key is not counted as
    written since."""
    world = _Applied(monkeypatch)
    monkeypatch.setattr(memory_rollback, "_INSERT_BATCH", 1)
    plan = _two_keys(world, action)
    read = store.memory_rows_by_identity_keys

    async def _raced(keys: list, **k: object) -> dict:
        # The batch's read, then a write of the key before the write's fenced check.
        found = await read(keys, **k)
        world.heads["raced"] = _row(_SHADOW, "raced", 301, "raced since", since)
        return found

    monkeypatch.setattr(store, "memory_rows_by_identity_keys", _raced)
    applied = await world.apply(plan, apart=apart)
    assert [r["memory_key"] for r in world.inserted] == ["later"]
    if action == "reinstate":
        assert (applied.reinstated, applied.reinstate_moved) == (1, 1)
    else:
        assert applied.removed == 1


@pytest.mark.parametrize("apart", [False, True], ids=["call", "pass"])
async def test_a_shadow_head_erased_between_the_applys_read_and_its_write_is_left(
    monkeypatch: pytest.MonkeyPatch, apart: bool
) -> None:
    """The apply, of the call or of the pass, of two batches of the shadow to reinstate:
    the first key's head is erased after the batch read it and before the write's fenced
    check. Fails when the key is written back, when the batch fails rather than reading
    the heads again, or when the key is counted as written since: an erased key has no
    head, and a rollback never brings one back."""
    world = _Applied(monkeypatch)
    monkeypatch.setattr(memory_rollback, "_INSERT_BATCH", 1)
    plan = _two_keys(world, "reinstate")
    read = store.memory_rows_by_identity_keys

    async def _erased(keys: list, **k: object) -> dict:
        # The batch's read, then an erasure of the key before the write's fenced check.
        found = await read(keys, **k)
        world.heads.pop("raced", None)
        return found

    monkeypatch.setattr(store, "memory_rows_by_identity_keys", _erased)
    applied = await world.apply(plan, apart=apart)
    assert [r["memory_key"] for r in world.inserted] == ["later"]
    assert (applied.reinstated, applied.reinstate_moved) == (1, 0)


async def _raced_statements(monkeypatch: pytest.MonkeyPatch, refusal: Exception | None) -> list:
    """The statements the call's apply of `_two_keys` sends on ClickHouse, one key a batch,
    when the first key's head is written, under a label the caller does not read, after the
    batch read it and before the write's fenced check, and the write's admission raises
    `refusal` over that head (None: admits it). Each read of heads, of the heads held
    apart, ClickHouse query and insert is listed in order."""
    from server.memory.domain.admission import admit
    from server.memory.store import write_fence

    world = _Applied(monkeypatch)
    monkeypatch.setattr(memory_rollback, "_INSERT_BATCH", 1)
    plan = _two_keys(world, "reinstate")
    sent: list[str] = []
    read = store.memory_rows_by_identity_keys
    query, insert = world.ch.query_all, world.ch.insert

    async def _raced(keys: list, **k: object) -> dict:
        sent.append("heads")
        found = await read(keys, **k)
        world.heads["raced"] = _row(_SHADOW, "raced", 301, "raced since", _THEIRS)
        return found

    async def _query(sql: str, *a: Any, **k: Any) -> list:
        sent.append(" ".join(sql.split())[:60])
        return await query(sql, *a, **k)

    async def _insert(table: str, *a: Any, **k: Any) -> None:
        sent.append(f"insert {table}")
        await insert(table, *a, **k)

    async def _held_apart(heads: Any, **_k: object) -> set:
        sent.append("held apart")
        return set()

    def _admit(rows: Any, current: Any, **k: Any) -> None:
        head = next((h for key, h in current.items() if key[-1] == "raced"), None)
        if refusal is not None and head is not None and head.version == 301:
            raise refusal
        admit(rows, current, **k)

    monkeypatch.setattr(store, "memory_rows_by_identity_keys", _raced)
    monkeypatch.setattr(world.ch, "query_all", _query)
    monkeypatch.setattr(world.ch, "insert", _insert)
    monkeypatch.setattr(write_fence, "admit", _admit)
    monkeypatch.setattr(memory_rollback.protection_gate, "keys_held_apart", _held_apart)
    applied = await world.apply(plan, apart=False)
    assert [r["memory_key"] for r in world.inserted] == ["later"]
    assert (applied.reinstated, applied.reinstate_moved) == (1, 1)
    return sent


@pytest.mark.parametrize("refusal", ["suite", "review", "protection"])
async def test_a_hidden_head_written_before_the_write_sends_the_same_statements_either_way(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """The call's apply of two batches of the shadow on ClickHouse: the first key's head is
    written, under a label the caller does not read, after the batch read it and before the
    write's fenced check, and the write's admission would refuse that head (a required
    suite, the review rule, a protection) or admit it. Fails when the two send different
    statements, so the call's time would tell the caller what that head holds, or when
    either does not leave the key and write the other."""
    from server.core.errors import AuthInsufficientError
    from server.memory.domain.protection import MemoryProtectedError

    error = {
        "suite": ChecksRequiredError([]),
        "review": AuthInsufficientError("review", reason="review_required"),
        "protection": MemoryProtectedError("raced", "pin", "text", memory_id=_ID, version=301),
    }[refusal]
    admitted = await _raced_statements(monkeypatch, None)
    assert await _raced_statements(monkeypatch, error) == admitted


async def test_a_delete_the_commit_refuses_a_live_copy_over_is_left_after_a_second_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call's apply of the shadow's reinstates, whose commit refuses the batch with
    `SourceDeletedError`, as the Postgres commit does for a live row over a head deleted
    since its read: the first key's head is a delete written since. Fails when the batch
    is not read again, when that key is written, or when it is not counted as written
    since while the other key is written."""
    from server.memory.store.pg_memory import SourceDeletedError

    world = _Applied(monkeypatch)
    plan = _two_keys(world, "reinstate")
    commits: list[list[str]] = []

    async def _commit(rows: list, read: list, *, landed: Any, on_commit: Any, **_k: object) -> int:
        commits.append([r["memory_key"] for r in rows])
        if len(commits) == 1:
            gone = _row(_SHADOW, "raced", 301, "raced now", _MINE)
            world.heads["raced"] = gone.model_copy(update={"tombstoned_at": _GONE})
            raise SourceDeletedError("the memory was deleted while it was read")
        world.inserted.extend(rows)
        on_commit()
        await landed()
        return len(rows)

    monkeypatch.setattr(store, "insert_versions_over_heads", _commit)
    applied = await world.apply(plan, apart=False)
    assert commits == [["raced", "later"], ["later"]]
    assert [r["memory_key"] for r in world.inserted] == ["later"]
    assert (applied.reinstated, applied.reinstate_moved) == (1, 1)


@pytest.mark.parametrize("refusal", ["suite", "review"])
async def test_an_admission_refusal_over_unmoved_heads_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """The call's apply of the shadow's reinstates, whose commit's admission refuses the
    batch (a required suite, the review rule) over the heads the batch read, which the
    commit compares first. Fails when the refusal does not reach the caller, or when the
    batch is committed again."""
    from server.core.errors import AuthInsufficientError

    world = _Applied(monkeypatch)
    plan = _two_keys(world, "reinstate")
    commits: list[list[str]] = []
    error = (
        ChecksRequiredError([])
        if refusal == "suite"
        else AuthInsufficientError("review", reason="review_required")
    )

    async def _commit(rows: list, read: list, **_k: object) -> int:
        commits.append([r["memory_key"] for r in rows])
        raise error

    monkeypatch.setattr(store, "insert_versions_over_heads", _commit)
    with pytest.raises(type(error)):
        await world.apply(plan, apart=False)
    assert (commits, world.inserted) == ([["raced", "later"]], [])


async def test_a_refusal_raised_once_the_batch_landed_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call's apply of the shadow's reinstates, whose commit marks the batch in and
    then raises a moved head's refusal. Fails when the batch is committed a second time,
    which a batch in already is not, or when the refusal does not reach the caller."""
    from server.memory.store import pg_memory

    world = _Applied(monkeypatch)
    plan = _two_keys(world, "reinstate")
    commits: list[list[str]] = []
    error = pg_memory.HeadChangedError("the memory changed while it was read")

    async def _commit(rows: list, read: list, *, on_commit: Any, **_k: object) -> int:
        commits.append([r["memory_key"] for r in rows])
        world.heads["raced"] = _row(_SHADOW, "raced", 301, "raced other", _THEIRS)
        on_commit()
        raise error

    monkeypatch.setattr(store, "insert_versions_over_heads", _commit)
    with pytest.raises(type(error)):
        await world.apply(plan, apart=False)
    assert commits == [["raced", "later"]]


@pytest.mark.parametrize("refusal", ["head", "policy"])
async def test_a_batch_refused_at_every_round_answers_503(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """The call's apply of a batch of the shadow whose commit is refused at every read,
    for a head that changed since the read or for a write policy changed since its check.
    Fails when a moved head is read again other than LOOM_PG_ADMISSION_ROUNDS times past
    the first, when a changed policy, which no read clears, is read again at all, when
    anything is written, or when the call answers other than 503 `ADMISSION_CONTENDED`
    with a retry hint."""
    from server.memory.store import pg_memory
    from server.settings import settings

    world = _Applied(monkeypatch)
    plan = _two_keys(world, "reinstate")
    commits: list[list[str]] = []

    async def _commit(rows: list, read: list, **_k: object) -> int:
        commits.append([r["memory_key"] for r in rows])
        if refusal == "head":
            raise pg_memory.HeadChangedError("the memory changed while it was read")
        raise pg_memory.AdmissionContendedError("the write policy changed while it was checked")

    monkeypatch.setattr(store, "insert_versions_over_heads", _commit)
    with pytest.raises(pg_memory.AdmissionContendedError) as refused:
        await world.apply(plan, apart=False)
    assert len(commits) == (1 + settings.pg_admission_rounds if refusal == "head" else 1)
    assert world.inserted == []
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["code"]) == (503, "ADMISSION_CONTENDED")
    assert refused.value.extra["retry_after_s"] == 1


async def test_the_namespaces_own_batches_write_without_the_exact_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The apply of a key to reinstate in the namespace, which the caller reads whole, and
    in its shadow. Fails when the namespace's batch is written with the exact head check,
    which only a name whose rows the caller may not read whole takes, or the shadow's
    without it, or without comparing its heads before the admission (`heads_first`)."""
    world = _Applied(monkeypatch)
    commit = store.insert_versions_over_heads
    exact: dict[str, tuple[bool, bool]] = {}

    async def _commit(rows: list, read: list, **k: Any) -> int:
        exact[rows[0]["namespace"]] = (k["exact"], k["heads_first"])
        return await commit(rows, read, **k)

    monkeypatch.setattr(store, "insert_versions_over_heads", _commit)
    for name in (_NS, _SHADOW):
        world.versions["k", 200] = _row(name, "k", 200, "k then", None if name == _NS else _MINE)
        world.heads["k"] = _row(name, "k", 300, "k now", None if name == _NS else _MINE)
        plan = svc.RollbackPlan(
            reinstate=[svc.RollbackAction("a", "-", "-", "k", "reinstate", 300, 200)]
        )
        await memory_rollback.apply_rollback(
            "o",
            name,
            plan,
            applied_at=datetime(2026, 2, 1),
            ch=world.ch,
            applied=memory_rollback.Applied(),
            checked=memory_rollback.Checked({}, 0),
        )
    assert exact == {_NS: (False, False), _SHADOW: (True, True)}
    assert [r["namespace"] for r in world.inserted] == [_NS, _SHADOW]


async def test_the_pass_audits_a_key_protected_since_its_read_under_its_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass's apply of a page: one key it writes, and two whose heads, under label sets
    of their own, turned protected between the read and the apply, one to reinstate and one
    to remove. Fails when it writes either, does not count them as protected, or leaves out
    of the labels its audit row carries those of the rows and heads it kept, so a reader who
    does not read them is served a count of protected keys under them."""
    world = _Applied(monkeypatch)
    plan = svc.RollbackPlan()
    for key, head in (("kept", _THEIRS), ("pinned", (3, ("user:third#kept",)))):
        world.versions[key, 200] = _row(_SHADOW, key, 200, f"{key} then", _MINE)
        world.heads[key] = _row(_SHADOW, key, 300, f"{key} now", head)
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 300, 200))
    world.heads["born_pinned"] = _row(_SHADOW, "born_pinned", 300, "born", (4, ("user:x#kept",)))
    plan.remove.append(svc.RollbackAction("a", "-", "-", "born_pinned", "remove", 300, 0))

    async def _skipper(org: str, namespace: str, action: str, **_k: object) -> Any:
        return lambda head: "pinned" in head.memory_key

    monkeypatch.setattr(memory_rollback.protection_gate, "skipper", _skipper)
    applied = await world.apply(plan)
    assert [r["memory_key"] for r in world.inserted] == ["kept"]
    assert (applied.reinstated, applied.reinstate_protected, applied.remove_protected) == (1, 1, 1)
    assert sorted(e["label_set_id"] for e in applied.labels or []) == [1, 2, 3, 4]


async def test_a_batch_a_commit_refused_counts_the_keys_it_leaves_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass's apply of a page whose commit is refused once, for a key protected since,
    and runs again: a key it writes and one whose head a blacklist sweep deleted and whose
    version then a pattern matches. Fails when the swept key is counted as left once per
    run of the batch."""
    from server.memory.domain.protection import MemoryProtectedError

    world = _Applied(monkeypatch)
    plan = svc.RollbackPlan()
    for key in ("kept", "swept"):
        value = "refused text" if key == "swept" else f"{key} then"
        world.versions[key, 200] = _row(_SHADOW, key, 200, value, _MINE)
        world.heads[key] = _row(_SHADOW, key, 300, f"{key} now", _THEIRS)
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 300, 200))
    world.heads["swept"] = world.heads["swept"].model_copy(
        update={"tombstoned_at": _GONE, "expire_reason": "blacklist.sweep:p-1"}
    )
    write = memory_rollback._write
    runs: list[int] = []

    async def _refused_once(*a: Any, **k: Any) -> Any:
        runs.append(len(runs))
        if len(runs) == 1:
            raise MemoryProtectedError("kept", "pin", "text", memory_id=_ID, version=300)
        return await write(*a, **k)

    monkeypatch.setattr(memory_rollback, "_write", _refused_once)
    monkeypatch.setattr(
        memory_rollback.protection_gate, "keys_held_apart", AsyncMock(return_value=set())
    )
    applied = await world.apply(plan)
    assert runs == [0, 1]
    assert (applied.reinstated, applied.left) == (1, 1)


# ---------------------------------------------------------------- the statements

_PLAIN = (0, ())
_ID = "22222222-2222-2222-2222-222222222222"


def _memory_rows(table: str, rows: Iterable[tuple[Any, ...]]) -> str:
    """An insert of `rows`, (namespace, key, version, (label set, entries)[, columns]),
    into `table`: each row of a key holds the key's one memory id, and the columns a row
    names beside its label are its own. Every column a reinstatement carries with an
    insert-time default holds a fixed value, as a written row does."""
    defaults = {
        "pinned": 0,
        "pinned_by": "",
        "actor": "",
        "content_sha256": "",
        "tombstoned_at": None,
        "reach_removed": [],
    }
    names = list(defaults)
    values = []
    for ns, key, version, label, *more in rows:
        extra = more[0] if more else {}
        own = ", ".join(repr(extra.get(c, d)) for c, d in defaults.items())
        values.append(
            f"('o', '{ns}', 'a', '-', '-', '{key}', '{_ID}', {version}, {label[0]},"
            f" {list(label[1])!r}, '2026-01-01 00:00:00', '2026-01-01 00:00:00', {own})".replace(
                "None", "NULL"
            )
        )
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, label_set_id, input_namespaces, created_at, last_reinforced_at,"
        f" {', '.join(names)})"
        f" VALUES {', '.join(values)}"
    )


async def _terms(monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> Any:
    """The terms `namespace_rollback.change_rows` renders for a caller of `scope`."""
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
    return await memory_rollback.label_terms("o", _SHADOW)


@needs_clickhouse
async def test_the_change_read_keeps_the_keys_the_caller_sees_change_or_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: a key is the caller's when every row it has is one its label scope
    admits, or one of the two is admitted, the version then live or the head; a key whose
    head it does not read is the pass's. Fails when a key is read on the wrong side, when
    the bound of a read counts the keys it leaves out, when a head that holds what its
    version then held is read, when a key no plan writes, or one that comes into the
    caller's reads, comes before one it sees change otherwise, when a delete the caller
    reads over a version it does not is not settled, when a head the caller does not read
    is marked protected, when a key that comes into the caller's reads takes a place in the
    bound or is not counted past it, or when a key that goes out of them sorts, or takes a
    place, otherwise than a key created since."""
    # Each head holds other text than its version then, but the one a rollback returned.
    now = {"content_sha256": "now"}
    pinned = {**now, "pinned": 1, "pinned_by": "human:p"}
    gone = {**now, "tombstoned_at": "2026-01-02 00:00:00"}
    history = [
        (_SHADOW, "a/theirs", 100, _THEIRS),
        (_SHADOW, "b/mine", 100, _MINE),
        # Kept for the caller then, for another person now: it comes back.
        (_SHADOW, "c/kept_since", 100, _MINE),
        # Kept for another person then, the caller's now: it goes away.
        (_SHADOW, "d/shared_since", 100, _THEIRS),
        (_SHADOW, "h/returned", 100, _MINE),
        # The caller's row now is a delete over a version it does not read: gone already.
        (_SHADOW, "j/deleted_since", 100, _THEIRS),
        (_SHADOW, "k/pinned_since", 100, _MINE),
        # Kept for another person then, the caller's now, and no one holds it: it goes away.
        (_SHADOW, "l/shared_since", 100, _THEIRS),
        (_NS, "e/plain", 100, _PLAIN),
    ]
    heads = [
        (_SHADOW, "a/theirs", 300, _THEIRS, now),
        (_SHADOW, "b/mine", 300, _MINE, now),
        (_SHADOW, "c/kept_since", 300, _THEIRS, pinned),
        (_SHADOW, "d/shared_since", 300, _MINE, pinned),
        (_SHADOW, "f/born_mine", 300, _MINE, now),
        (_SHADOW, "g/born_theirs", 300, _THEIRS, now),
        # Returned to its version then by an earlier rollback.
        (_SHADOW, "h/returned", 400, _MINE),
        (_SHADOW, "i/born_gone", 300, _MINE, gone),
        (_SHADOW, "j/deleted_since", 300, _MINE, gone),
        # Its text is the same: only the pin changed.
        (_SHADOW, "k/pinned_since", 300, _MINE, {"pinned": 1, "pinned_by": "human:p"}),
        (_SHADOW, "l/shared_since", 300, _MINE, now),
        (_NS, "e/plain", 300, _PLAIN, now),
    ]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", history + heads),
        _memory_rows("memory", heads),
    )

    async def rows(scope: Any, *, unread: bool = False, **kw: Any) -> list[dict[str, Any]]:
        terms = await _terms(monkeypatch, scope)
        return await store.rollback_change_rows(
            "o", _SHADOW, 200, terms=terms.others() if unread else terms, ch=ch, **kw
        )

    async def read(scope: Any, **kw: Any) -> list[tuple[Any, ...]]:
        return [
            (r["memory_key"], r["seen_now"], r["seen_at"], r["protected_now"], r["settled"])
            for r in await rows(scope, **kw)
        ]

    assert await read(_READS_MINE, keep_protected=True) == [
        ("b/mine", 1, 1, 0, 0),
        ("f/born_mine", 1, 0, 0, 0),
        ("l/shared_since", 1, 0, 0, 0),
        ("c/kept_since", 0, 1, 0, 0),
        ("d/shared_since", 1, 0, 1, 0),
        ("i/born_gone", 1, 0, 0, 1),
        ("j/deleted_since", 1, 0, 0, 1),
        ("k/pinned_since", 1, 1, 1, 0),
    ]
    # The pass's keys, in key order, a protected head among them: none whose head the
    # caller reads, whether or not it reads the version then.
    assert await read(_READS_MINE, unread=True, keep_protected=True, page=svc.Page()) == [
        ("a/theirs", 0, 0, 0, 0),
        ("c/kept_since", 0, 1, 1, 0),
        ("g/born_theirs", 0, 0, 0, 0),
    ]
    # A key that goes out of the caller's reads takes a place in the bound as the key
    # created since does, and sorts with it: with no protection to keep it, the pinned one
    # is the first past a bound of one. With the protection's mark, the other is left past
    # a bound of two. Past a bound of three, the key that comes back into its reads leaves
    # nothing that takes a place, and it is counted on each row, those within a bound that
    # leaves it out too.
    assert [r[0] for r in await read(_READS_MINE, limit=1)] == ["b/mine", "d/shared_since"]
    bounded = await rows(_READS_MINE, limit=2, keep_protected=True)
    assert [r["memory_key"] for r in bounded] == ["b/mine", "f/born_mine", "l/shared_since"]
    assert memory_rollback.left_past(bounded, 2)
    assert {(r["one_row"], r["seen_reinstate"]) for r in bounded} == {(0, 1)}
    bounded = await rows(_READS_MINE, limit=3, keep_protected=True)
    assert [r["memory_key"] for r in bounded][3:] == ["c/kept_since"]
    assert not memory_rollback.left_past(bounded, 3)
    assert [r[0] for r in await read(_READS_BOTH)] == [
        "a/theirs",
        "b/mine",
        "c/kept_since",
        "d/shared_since",
        "f/born_mine",
        "g/born_theirs",
        "j/deleted_since",
        "k/pinned_since",
        "l/shared_since",
        "i/born_gone",
    ]
    assert await read(label_scope.LabelScope(targets=(_NS,))) == []


@needs_clickhouse
async def test_the_labels_read_of_named_keys_holds_those_that_come_into_the_callers_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: the caller reads its own set and a third. Of the keys it names, two
    it reads whole, two come into its reads from versions of each set then, one goes out
    of them (kept for another person then, the caller's now), and one is another person's;
    a key it does not name comes into its reads too. A change read bounded to the two it
    reads whole counts the two that come into its reads past the bound. Fails when the
    labels read does not hold the label of the version then of each named key that comes
    into its reads, once, or holds another key's: the one going out of its reads, the
    other person's or the one it does not name."""
    now = {"content_sha256": "now"}
    history = [
        (_SHADOW, "b/mine", 100, _MINE),
        (_SHADOW, "c/kept_since", 100, _MINE),
        (_SHADOW, "d/other_since", 100, _OTHER),
        (_SHADOW, "e/theirs", 100, _THEIRS),
        (_SHADOW, "f/unnamed", 100, _MINE),
        (_SHADOW, "g/shared_since", 100, _THEIRS),
    ]
    heads = [
        (_SHADOW, "a/born_mine", 300, _MINE, now),
        (_SHADOW, "b/mine", 300, _MINE, now),
        (_SHADOW, "c/kept_since", 300, _THEIRS, now),
        (_SHADOW, "d/other_since", 300, _THEIRS, now),
        (_SHADOW, "e/theirs", 300, _THEIRS, now),
        (_SHADOW, "f/unnamed", 300, _THEIRS, now),
        (_SHADOW, "g/shared_since", 300, _MINE, now),
    ]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", history + heads),
        _memory_rows("memory", heads),
    )
    terms = await _terms(monkeypatch, _READS_MINE_AND_OTHER)
    named = [
        "a/born_mine",
        "b/mine",
        "c/kept_since",
        "d/other_since",
        "e/theirs",
        "g/shared_since",
    ]
    bounded = await store.rollback_change_rows(
        "o", _SHADOW, 200, limit=1, terms=terms, memory_keys=named, ch=ch
    )
    assert [r["memory_key"] for r in bounded] == ["a/born_mine", "b/mine"]
    assert {r["seen_reinstate"] for r in bounded} == {2}
    labels = await store.rollback_incoming_labels(
        "o", _SHADOW, 200, memory_keys=named, terms=terms, ch=ch
    )
    assert [
        (r["memory_key"], r["label_set_id"], list(r["reach_removed"]), list(r["input_namespaces"]))
        for r in labels
    ] == [
        ("c/kept_since", _MINE[0], [], list(_MINE[1])),
        ("d/other_since", _OTHER[0], [], list(_OTHER[1])),
    ]


@needs_clickhouse
@pytest.mark.parametrize("labelled", [True, False], ids=["the-shadow", "a-plain-namespace"])
async def test_the_change_read_sent_again_reads_on_past_the_keys_returned(
    monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """On the tables: five keys of the caller changed, in the shadow beside five kept for
    another person, or in a namespace with no label. Each pass takes two and writes their
    version then over their head, as a reinstatement does, above the instant. Fails when a
    pass reads a key an earlier one returned, so the read never says it holds every key
    and the keys past the first two are never read."""
    ns = _SHADOW if labelled else _NS
    history = [(ns, f"m{i}", 100, _MINE if labelled else _PLAIN) for i in range(5)]
    if labelled:
        history += [(ns, f"t{i}", 100, _THEIRS) for i in range(5)]
    then = {key: (label, {"content_sha256": "then"}) for _, key, _, label in history}
    heads = [(ns, key, 300, label, {"content_sha256": "now"}) for ns, key, _, label in history]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", [(*h, then[h[1]][1]) for h in history] + heads),
        _memory_rows("memory", heads),
    )
    terms = await _terms(monkeypatch, _READS_MINE) if labelled else None
    passes: list[tuple[list[str], bool]] = []
    version = 400
    for _ in range(4):
        rows = await store.rollback_change_rows("o", ns, 200, limit=2, terms=terms, ch=ch)
        plan = svc.plan_rollback(rows[:2])
        keys = [a.memory_key for a in plan.reinstate]
        passes.append((keys, memory_rollback.left_past(rows, 2)))
        for key in keys:
            version += 1
            row = (ns, key, version, *then[key])
            ch.setup += [_memory_rows("memory", [row]), _memory_rows("memory_versions", [row])]
    assert passes == [(["m0", "m1"], True), (["m2", "m3"], True), (["m4"], False), ([], False)]


@needs_clickhouse
async def test_the_pass_reads_each_range_of_heads_once_past_the_keys_it_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables, two heads a page: keys kept for another person changed, one of them
    with an empty agent, user, session and key, beside a key of the caller's own, and a key
    kept for another person with no head, which the history holds alone. A key kept for
    another person is written inside the second range once its end was read. The pass
    writes none of them (a suite holds each, say). Fails when a page reads a key past the
    head that ends its range, one an earlier page read, the caller's key or the key with
    no head, so a pass reads the shadow's rows more than once or never reaches the keys
    past those it leaves; when a range that holds more change rows than a page loses the
    rest; or when the first page leaves out the key that sorts first."""
    monkeypatch.setattr(memory_rollback, "_PAGE", 2)
    keys = ("", "m0", "t0", "t0z", "t1", "t2", "t3", "t4")
    history = [(_SHADOW, key, 100, _MINE if key == "m0" else _THEIRS) for key in keys]
    heads = [
        (ns, key, 300, label, {"content_sha256": "now"})
        for ns, key, _, label in history
        if key != "t0z"
    ]
    # The first key's agent, user and session are empty too.
    blank = ("'a', '-', '-', ''", "'', '', '', ''")
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", history + heads).replace(*blank),
        _memory_rows("memory", heads).replace(*blank),
    )
    # Written inside the second range once its end was read.
    late = [
        (_SHADOW, "t0a", 100, _THEIRS),
        (_SHADOW, "t0a", 300, _THEIRS, {"content_sha256": "now"}),
    ]
    others = (await _terms(monkeypatch, _READS_MINE)).others()
    pages: list[list[tuple[str, str]]] = []
    page: svc.Page | None = svc.Page()
    while page is not None:
        page = replace(page, upto=await memory_rollback._page_end("o", _SHADOW, page, None, ch))
        if len(pages) == 1:
            ch.setup += [
                _memory_rows("memory_versions", late),
                _memory_rows("memory", late[1:]),
            ]
        rows = await store.rollback_change_rows(
            "o", _SHADOW, 200, limit=2, terms=others, page=page, ch=ch
        )
        pages.append([(r["agent"], r["memory_key"]) for r in rows[:2]])
        page = memory_rollback._next_page(page, rows)
    assert pages == [
        # The range up to the caller's key, which the pass does not read.
        [("", "")],
        # Three change rows in a range of two heads: the page takes two, and the next goes
        # on from the second.
        [("a", "t0"), ("a", "t0a")],
        [("a", "t1"), ("a", "t2")],
        [("a", "t3"), ("a", "t4")],
        [],
    ]


@needs_clickhouse
async def test_a_row_of_a_set_read_on_the_callers_own_rows_is_read_when_it_wrote_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A set the caller reads on the rows it wrote alone (`LabelScope.own_only`). Fails
    when the caller's own row of it is not the caller's, in the change read or the oldest
    version, or when another writer's is."""
    own = (3, ("user:owner#kept",))
    rows = [
        (_SHADOW, "a/written_by_me", 100, own, {"actor": "human:me"}),
        (_SHADOW, "b/written_by_them", 90, own, {"actor": "human:them"}),
    ]
    heads = [(ns, k, 300, label, {**x, "content_sha256": "now"}) for ns, k, _, label, x in rows]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", rows + heads),
        _memory_rows("memory", heads),
    )
    scope = label_scope.LabelScope(
        targets=(_NS,), own_only={_SHADOW: frozenset({3})}, own_actor="human:me"
    )
    terms = await _terms(monkeypatch, scope)
    mine = await store.rollback_change_rows("o", _SHADOW, 200, terms=terms, ch=ch)
    others = await store.rollback_change_rows("o", _SHADOW, 200, terms=terms.others(), ch=ch)
    assert [r["memory_key"] for r in mine] == ["a/written_by_me"]
    assert [r["memory_key"] for r in others] == ["b/written_by_them"]
    assert await store.earliest_readable_version("o", _SHADOW, ch=ch) == 100


@needs_clickhouse
async def test_the_earliest_version_judges_each_shadow_version_by_its_own_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: the namespace's own versions, and the shadow's that the caller
    reads. Fails when the oldest version counts a version kept for another person, by the
    shadow's name in the namespace's own read or in the shadow's, or leaves out a version
    of the namespace or of the caller's set."""
    ch = LocalCH(
        ddl("memory_versions"),
        _memory_rows(
            "memory_versions",
            [
                (_SHADOW, "a/theirs", 5, _THEIRS),
                (_SHADOW, "b/mine", 9, _MINE),
                (_SHADOW, "b/mine", 12, _THEIRS),
                (_NS, "e/plain", 11, _PLAIN),
            ],
        ),
    )
    now = datetime.now(UTC)
    none = label_scope.LabelScope(targets=(_NS,))
    for scope, readable, oldest in ((_READS_MINE, 9, 9), (_READS_BOTH, 5, 5), (none, 0, 11)):
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
        assert await store.earliest_readable_version("o", _SHADOW, ch=ch) == readable
        found = await memory_rollback.earliest_version(
            "o", _NS, retention_days=None, now=now, ch=ch
        )
        assert found == oldest


def _stored(row: Any, **raw: Any) -> dict[str, Any]:
    """`row` as a writer stored it, with the columns of `raw` as given, whatever the row
    builder would write: a column left None takes its default, but the reinforcement
    stamp, which a written row carries, holds the row's `created_at`."""
    built = store.build_memory_version_row(row) | raw
    built["last_reinforced_at"] = built.get("last_reinforced_at") or row.created_at
    return {k: v for k, v in built.items() if v is not None}


# The columns a reinstatement writes otherwise than the version it reinstates stored them:
# a sweep's marker on a live row, memory.amend's prefix and a move marker, a proposal's
# review, a hold's and an attestation's marks without them, a capture schedule on a pinned
# row.
_RAW = {
    "status": "proposed",
    "requires_review": 0,
    "pinned": 1,
    "pinned_by": "human:p",
    "verified_by": "",
    "verified_via": "cli",
    "expire_reason": "blacklist.sweep:p-1",
    "source_trace": "amend:run:1\nmoved:11111111-1111-1111-1111-111111111111:old",
    "capture_demote_days": 7,
}


@needs_clickhouse
async def test_a_head_a_reinstatement_wrote_holds_its_version_then(tmp_path: Path) -> None:
    """On the tables: a version then whose stored columns are not those a reinstatement
    writes, and a head written over it since. Fails when the change read does not find the
    key, or still finds it once the row `_reinstate_row` builds is written over the head,
    so a rollback sent again plans it every time."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    then = _row(_NS, "a/raw", 100, "then")
    head = _row(_NS, "a/raw", 300, "now").model_copy(update={"content_sha256": "now"})
    await ch.insert("loom.memory_versions", [_stored(then, **_RAW), _stored(head)])
    await ch.insert("loom.memory", [_stored(head)])
    assert [r["memory_key"] for r in await store.rollback_change_rows("o", _NS, 200, ch=ch)] == [
        "a/raw"
    ]
    (was,) = await store.fetch_version_rows("o", _NS, [("a/raw", 100)], ch=ch)
    row = memory_rollback._reinstate_row(was, head, datetime(2026, 2, 1))
    assert (row["pinned_by"], row["requires_review"], row["capture_demote_days"]) == (
        "human:p",
        1,
        None,
    )
    await ch.insert("loom.memory_versions", [_stored(was, **row)])
    await ch.insert("loom.memory", [_stored(was, **row)])
    assert await store.rollback_change_rows("o", _NS, 200, ch=ch) == []


@needs_clickhouse
@pytest.mark.parametrize("aside_then", [False, True], ids=["set-aside-since", "set-aside-then"])
async def test_a_decision_reinstated_over_another_set_aside_state_holds_its_version_then(
    tmp_path: Path, aside_then: bool
) -> None:
    """On the tables: a decision set aside since the instant, or set aside then and taken
    up again since. The row `_reinstate_row` builds carries memory.set_aside's prefix,
    since its set-aside state differs from the head's. Fails when the change read does not
    find the key, or still finds it once that row is written over the head, so a rollback
    sent again plans it every time."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    aside = {"tags": [SET_ASIDE_TAGS[0]], "source_trace": set_aside_trace("run:1")}
    taken_up = {"tags": [], "source_trace": "run:1"}
    then = _row(_NS, "a/decision", 100, "chosen").model_copy(
        update={"memory_type": "decision", **(aside if aside_then else taken_up)}
    )
    head = then.model_copy(update={"version": 300, **(taken_up if aside_then else aside)})
    await ch.insert("loom.memory_versions", [_stored(then), _stored(head)])
    await ch.insert("loom.memory", [_stored(head)])
    found = await store.rollback_change_rows("o", _NS, 200, ch=ch)
    assert [r["memory_key"] for r in found] == ["a/decision"]
    (was,) = await store.fetch_version_rows("o", _NS, [("a/decision", 100)], ch=ch)
    row = memory_rollback._reinstate_row(was, head, datetime(2026, 2, 1))
    assert row["source_trace"] == set_aside_trace("run:1")
    await ch.insert("loom.memory_versions", [_stored(was, **row)])
    await ch.insert("loom.memory", [_stored(was, **row)])
    assert await store.rollback_change_rows("o", _NS, 200, ch=ch) == []


@needs_clickhouse
@pytest.mark.parametrize(
    "column,then,now",
    [
        ("pinned_by", {"pinned": 1, "pinned_by": "human:a"}, {"pinned": 1, "pinned_by": "human:b"}),
        ("requires_review", {"requires_review": 1}, {"requires_review": 0}),
        (
            "verified_via",
            {"verified_by": "human:v", "verified_via": "cli"},
            {"verified_by": "human:v", "verified_via": "api"},
        ),
        ("expire_reason", {"expire_reason": "ttl"}, {"expire_reason": "policy"}),
        ("source_trace", {"source_trace": "run:1"}, {"source_trace": "run:2"}),
        ("capture_demote_days", {"capture_demote_days": 7}, {"capture_demote_days": 30}),
    ],
)
async def test_a_head_that_differs_from_its_version_then_in_one_column_changed(
    tmp_path: Path, column: str, then: dict[str, Any], now: dict[str, Any]
) -> None:
    """On the tables: a head that holds its version then but for one column the row
    builder writes again on a carried version. Fails when the change read takes the two
    for the same, so the rollback leaves the column as it is now."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    was = _stored(_row(_NS, "a/one", 100, "same"), **then)
    head = _stored(_row(_NS, "a/one", 300, "same"), **now)
    await ch.insert("loom.memory_versions", [was, head])
    await ch.insert("loom.memory", [head])
    rows = await store.rollback_change_rows("o", _NS, 200, ch=ch)
    assert [r["memory_key"] for r in rows] == ["a/one"]
