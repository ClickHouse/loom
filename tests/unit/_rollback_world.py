"""The namespace and its derived shadow as `namespace.rollback` reads and writes them, for
the unit tests of its label rules: `World` holds their history and heads behind the
rollback's reads and writes, `seeded_world` seeds one, `removal_changed` adds a key of the
namespace whose rows carry the removal `ENTRY` (`carries`), `rollback` runs the call
(`rollback_input`) and waits for the pass it leaves (`pass_done`), `answer`, `audit` and
`served` reduce what it answered and audited, and `ApplyWorld` plays `apply_rollback` over
the heads and versions of one name, the namespace or its shadow. `memory_row` builds a
row of either name, `memory_rows` an insert of rows into a table and `stored` a row as a
writer stored it."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.memory.store as store
from server.core import audit_label, label_scope, leases, naming, request_work
from server.core import ch as ch_module
from server.core.diagnostics import codes_only
from server.core.past_time import record_bound_ns
from server.identity.api.models import NamespaceRollbackInput
from server.identity.app import namespace_rollback as handler
from server.memory.app import blacklist_guard
from server.memory.app import namespace_rollback as memory_rollback
from server.memory.domain import rollback as svc
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.store import key_slices

NS, SHADOW = "n", "n~derived"
# Label sets: the caller's own kept rows, and another person's.
MINE = (1, ("user:owner#kept",))
THEIRS = (2, ("user:someone#kept",))
READS_MINE = label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (1,)})
PREFIX = "notes/"
# The row kept for another person, under a key the caller may name.
HIDDEN = f"{PREFIX}k"
GONE = datetime(2026, 1, 2)
# A removal entry that lapsed: a row that carries it is hidden from a caller who does not
# hold it, though the row is stored in the namespace itself.
ENTRY = "src#1:everyone"
# The scope of a caller who does not hold it.
HIDES = label_scope.LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, unheld={NS: (ENTRY,)})
# The key of the namespace whose rows carry the removal.
REMOVED = f"{PREFIX}removed"
# The label of a row of the namespace: no label set, no entries.
PLAIN = (0, ())
MEMORY_ID = "22222222-2222-2222-2222-222222222222"


def memory_row(namespace: str, key: str, version: int, value: object, label: Any = None) -> Any:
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
        # As every writer stores it: an expiry's version keeps this time.
        updated_at=datetime(2026, 1, 1),
        expires_at=None,
        **over,
    )


def stored(row: Any, **raw: Any) -> dict[str, Any]:
    """`row` as a writer stored it, with the columns of `raw` as given, whatever the row
    builder would write: a column left None takes its default, but the reinforcement
    stamp, which a written row carries, holds the row's `created_at`."""
    built = store.build_memory_version_row(row) | raw
    built["last_reinforced_at"] = built.get("last_reinforced_at") or row.created_at
    return {k: v for k, v in built.items() if v is not None}


def _state(row: Any) -> tuple[Any, ...]:
    """What the change read compares of a head and the version as of the instant."""
    return row.value, row.label_set_id, tuple(row.input_namespaces), row.tombstoned_at is None


def _marked(row: Any) -> bool:
    """Whether `row` carries the marker of an `anonymize` expiry."""
    return bool(row.redaction_reason.startswith(ANONYMIZED_REASON))


def _wrote(marked: Iterable[Any]) -> int:
    """The newest version an expiry wrote, of one key's live versions that carry the
    marker under one name, as the history tells it (`store.Anonymized`): the oldest of
    them, and a later one whose stamp is not older than its last edit."""
    rows = sorted(marked, key=lambda r: r.version)
    return max(r.version for r in rows if r is rows[0] or memory_rollback._by_an_expiry(r))


class World:
    """The namespace's and its shadow's history and heads as the rollback's reads find
    them, as the change read returns them (`store.rollback_change_rows`), with each read
    noted with whether the request counted it (`codes_only` is off), the versions that
    carry an expiry's marker under the keys' other name, which the change read reads,
    folded into the request's statement figures as the heads and versions read are
    (`request_work.note_ch_summary`), a required suite over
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
        self.covered = PREFIX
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
            if namespace == SHADOW and codes_only():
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

            def asked(key: str) -> bool:
                # The statement's key filter: the keys named, within the page.
                return not (
                    memory_keys
                    and key not in memory_keys
                    or after
                    and key <= after[-1]
                    or upto
                    and key > upto[-1]
                )

            # As the client folds the summary of what the statement's `other` leg read:
            # every live version that carries the marker under the other name of the
            # keys asked, whoever reads it.
            if marked := self._marked_under(naming.other_key_name(namespace), asked):
                summary(marked)
            for key in sorted({k for ns, k in known if ns == namespace}):
                if not asked(key):
                    continue
                head, was = self.heads.get((namespace, key)), self._then(namespace, key, version_at)
                v_now, v_at = (head.version if head else 0), (was.version if was else 0)
                if v_now == v_at:
                    continue
                # A delete over a delete holds what the version then held.
                if head and was and head.tombstoned_at and was.tombstoned_at:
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
                # A version then that an expiry under the key's other name covers, which
                # no plan puts back: the key is planned as one with no version then.
                withheld = bool(head) and self._withheld(namespace, key, was)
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
                        # The call writes the keys whose head the caller reads.
                        withheld = withheld and now
                        # A key that comes into the caller's reads: the version then alone.
                        row["one_row"] = int(bool(head) and then and not now)
                # A head the protection keeps stays counted as one.
                withheld = withheld and not row["protected_now"]
                # A head that holds what the version then held, unless no plan puts that
                # version back: a copy of it written since is removed as any head is.
                if head and was and _state(head) == _state(was) and not withheld:
                    continue
                row["withheld_then"] = int(withheld)
                # A delete over a version then no plan puts back is gone already.
                row["settled"] |= int(withheld and gone)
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

        async def _marked_through(
            org: str, namespace: str, keys: Iterable[Any], **_k: object
        ) -> dict[tuple[str, ...], store.Anonymized]:
            # The apply's history read: the live versions that carry the marker of an
            # `anonymize` expiry, of each key asked, under each of its two names: the
            # newest, and the newest an expiry wrote.
            asked = {key[-1] for key in keys}
            found: dict[tuple[str, ...], store.Anonymized] = {}
            for name in naming.key_names(namespace):
                note("expiries", name)
                marked = self._marked_under(name, asked.__contains__)
                summary(marked)
                by_key: dict[tuple[str, ...], list[Any]] = {}
                for r in marked:
                    at = (name, r.agent, r.user_id, r.session_id, r.memory_key)
                    by_key.setdefault(at, []).append(r)
                for at, rows in by_key.items():
                    found[at] = store.Anonymized(max(r.version for r in rows), _wrote(rows))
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
                    then, over = head, {"tombstoned_at": GONE}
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

        async def _no_window(org: str, namespace: str) -> None:
            return None

        async def _no_days(table: str, scopes: Any) -> dict[Any, int]:
            return dict.fromkeys(scopes, 0)

        async def _published(org: str, namespace: str, *, documents: bool) -> None:
            # The wait for the publication of what the caller reads, a read of the authority.
            note("published", namespace)

        monkeypatch.setattr(store, "earliest_version_in_namespace", _earliest)
        monkeypatch.setattr(store, "earliest_readable_version", _earliest_read)

        async def _guarded(org: str, namespace: str, **_k: object) -> frozenset:
            return frozenset({(org, NS)}) if self.protected else frozenset()

        monkeypatch.setattr(store, "rollback_change_rows", _changes)
        monkeypatch.setattr(store, "rollback_incoming_labels", _incoming_labels)
        monkeypatch.setattr(key_slices, "slice_end", _slice_end)
        monkeypatch.setattr(leases, "cluster_lease", _lease)
        monkeypatch.setattr(leases, "take", _take)
        monkeypatch.setattr(leases, "holder_row", _holder_row)
        monkeypatch.setattr(memory_rollback.protection_gate, "of", _guarded)
        monkeypatch.setattr(store, "fetch_version_rows", _versions)
        monkeypatch.setattr(store, "memory_rows_by_identity_keys", _heads)
        monkeypatch.setattr(store, "anonymized_through", _marked_through)
        monkeypatch.setattr(suite_holds, "required_cover", _cover)
        monkeypatch.setattr(suite_gate, "_reader", _reader)
        monkeypatch.setattr(memory_rollback, "apply_rollback", _apply)
        monkeypatch.setattr(memory_rollback, "wait_published", _published)
        monkeypatch.setattr(handler.past_time, "window_days", _no_window)
        monkeypatch.setattr(handler.retention_stamp, "index_ttl_days", _no_days)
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
        it, else its one version then; and, where an `anonymize` expiry wrote a version of
        the key above that one, the newest version that carries the expiry's marker, its
        head among them, or none when the version then is a delete: the expiry's version
        is of a life begun since."""
        older = [r for r in self.history.get((namespace, key), []) if r.version <= version_at]
        was = older[-1] if older else self.at.get((namespace, key))
        if was is None:
            return None
        held = [*self.history.get((namespace, key), []), self.heads.get((namespace, key))]
        marked = [r for r in held if r is not None and r.version > was.version and _marked(r)]
        if marked and was.tombstoned_at:
            return None
        return max(marked, key=lambda r: r.version, default=was)

    def _withheld(self, namespace: str, key: str, was: Any) -> bool:
        """Whether `was`, a key's version as of the instant under `namespace`, is one no
        rollback puts back: live, without the marker of an `anonymize` expiry, and at or
        below a version an expiry wrote under the key's other name (`_wrote`)."""
        if was is None or was.tombstoned_at or _marked(was):
            return False
        covers = self._marked_under(naming.other_key_name(namespace), lambda k: k == key)
        return bool(covers) and _wrote(covers) >= was.version

    def _marked_under(self, namespace: str, asked: Callable[[str], bool]) -> list[Any]:
        """Each live version stored under `namespace`, of a key `asked` admits, that
        carries the marker of an `anonymize` expiry, once: a delete that carries it is a
        copy of the version it removed."""
        heads = [r for (ns, _), r in self.heads.items() if ns == namespace]
        found = {
            (r.memory_key, r.version): r
            for r in [*self._rows(namespace), *heads]
            if asked(r.memory_key) and _marked(r) and not r.tombstoned_at
        }
        return list(found.values())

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
            self.at[namespace, key] = memory_row(namespace, key, 200, f"{key} then", label)
        self.heads[namespace, key] = memory_row(namespace, key, 300, f"{key} now", now or label)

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

        rows = self.versions(SHADOW, key)
        head = self.heads.get((SHADOW, key))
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
        head = self.heads.get((SHADOW, key))
        if head is None or head.tombstoned_at or not self._reads(head):
            return None
        return str(head.value)


def carries(row: Any) -> Any:
    """`row` carrying the removal `ENTRY`."""
    return row.model_copy(update={"reach_removed": [ENTRY]})


def removal_changed(
    world: World, key: str = REMOVED, *, then: bool = True, now: bool = True
) -> None:
    """A key of the namespace changed after the instant, its version then and its head
    carrying the removal as asked."""
    world.changed(NS, key)
    if then:
        world.at[NS, key] = carries(world.at[NS, key])
    if now:
        world.heads[NS, key] = carries(world.heads[NS, key])


def memory_rows(table: str, rows: Iterable[tuple[Any, ...]]) -> str:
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
            f"('o', '{ns}', 'a', '-', '-', '{key}', '{MEMORY_ID}', {version}, {label[0]},"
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


def seeded_world(
    monkeypatch: pytest.MonkeyPatch, *, hidden: bool, scope: Any = READS_MINE
) -> World:
    """A namespace key, a key of the shadow kept for the caller, a key born in the shadow
    under the caller's label after the instant, and with `hidden` a key of the shadow kept
    for another person: each changed after the instant."""
    world = World(monkeypatch, scope)
    world.changed(NS, f"{PREFIX}plain")
    world.changed(SHADOW, f"{PREFIX}mine", MINE)
    world.changed(SHADOW, f"{PREFIX}new", MINE, born=True)
    if hidden:
        world.changed(SHADOW, HIDDEN, THEIRS)
    return world


async def rollback(**over: Any) -> Any:
    """The rollback's answer, once the pass it leaves after the answer ended."""
    out = await handler.handle_namespace_rollback(rollback_input(**over))
    await pass_done()
    return out


def rollback_input(*, dry_run: bool, **over: Any) -> NamespaceRollbackInput:
    fields = {"org": "o", "namespace": NS, "as_of": datetime.now(UTC), "dry_run": dry_run}
    return NamespaceRollbackInput(**(fields | over))


def answer(out: Any) -> dict[str, Any]:
    """The answer less the instants the call stamps."""
    return out.model_dump(exclude={"as_of", "version_at", "applied_at"}) | {
        "applied": out.applied_at is not None
    }


def audit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if k not in ("as_of", "version_at")} for r in rows]


async def served(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Those of the audit rows `rows` the caller is served (`audit_label.served`)."""
    subjects = [json.dumps(r, default=str) for r in rows]
    return [r for r, ok in zip(rows, await audit_label.served("o", subjects), strict=True) if ok]


def pass_done() -> Any:
    """The passes the rollbacks left after their answers, once they ended."""
    return asyncio.gather(
        *(t for t in asyncio.all_tasks() if t.get_name() == memory_rollback.APART_TASK)
    )


class ApplyWorld:
    """`apply_rollback` over the heads and versions of one name, the namespace or its
    shadow, as the store reads them, with the rows it inserts and the pattern hits it
    counts. `apply` applies a plan of the shadow, or of `name`. A head of `under` is held
    under the name it is keyed by, and every other read of a key of that name finds none;
    `marked` holds the version an `anonymize` expiry wrote of a key in the history of a
    name, and `copies` the newest live copy of it there."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        import server.embedding as embedding

        self.versions: dict[tuple[str, int], Any] = {}
        self.heads: dict[str, Any] = {}
        # By (name, key).
        self.under: dict[tuple[str, str], Any] = {}
        self.marked: dict[tuple[str, str], int] = {}
        self.copies: dict[tuple[str, str], int] = {}
        self.inserted: list[dict[str, Any]] = []
        self.hits = AsyncMock()
        test = self

        async def _versions(org: str, ns: str, pairs: list, **_k: object) -> list:
            return [test.versions[p] for p in pairs if p in test.versions]

        async def _heads(keys: list, **_k: object) -> dict:
            named = {name for name, _ in test.under}
            found = {k: test.under[k[1], k[-1]] for k in keys if (k[1], k[-1]) in test.under}
            return found | {
                k: test.heads[k[-1]] for k in keys if k[1] not in named and k[-1] in test.heads
            }

        async def _nothing(*_a: object, **_k: object) -> None:
            return None

        async def _no_marks(*_a: object, **_k: object) -> dict:
            return {}

        async def _refused(*_a: object, **_k: object) -> None:
            raise AssertionError("a row the caller is not told of is refused")

        class _CH:
            async def query_all(self, sql: str, params: dict | None = None, **_: object) -> list:
                if "ids" in (params or {}):
                    # The history's marked versions of each key asked, by name.
                    asked = {(name, i[-1]) for name in params["names"] for i in params["ids"]}
                    return [
                        {
                            "namespace": name,
                            "agent": "a",
                            "user_id": "-",
                            "session_id": "-",
                            "memory_key": key,
                            "wrote": version,
                            "newest": test.copies.get((name, key), version),
                        }
                        for (name, key), version in test.marked.items()
                        if (name, key) in asked
                    ]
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

    async def apply(self, plan: Any, *, apart: bool = True, name: str = SHADOW) -> Any:
        applied = memory_rollback.Applied(labels=[])
        await memory_rollback.apply_rollback(
            "o",
            name,
            plan,
            applied_at=datetime(2026, 2, 1),
            ch=self.ch,
            applied=applied,
            checked=memory_rollback.Checked({}, 0),
            apart=apart,
        )
        return applied


_HIT = blacklist_guard.BlacklistPattern("p-1", "o", NS, "refused", "substring", "org", "no")
