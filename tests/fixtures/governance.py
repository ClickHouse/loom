"""In-memory stand-ins for the governance journal's stores and keys.

- `AuditKeyRing`: Ed25519 audit keys by kid, each activating a day after the one before,
  signing notes in the signed-note format as `audit_keys.sign_note` does (AuditKeyGone for
  a kid in `gone`, whose private part was blanked), and answering `audit_keys.active` and
  `audit_keys.keys`.
- `MemoryJournalStore`: the bucket store (`BucketStore`) over a dict, with the bucket's
  create-if-absent refusal, compliance lock and versions: a second write of a key is
  refused, a locked object cannot be deleted, and a write over a key without the condition
  or a delete marker lists as a version of it. Two stores over one `objects` dict are two
  writers.
- `JournalPg`: `loom.governance_journal`, its head row and its key table, answering the
  statements `PostgresStore` sends, with the head row's lock and a rolled-back
  transaction leaving nothing.
- `journal_env`: a deployment id, a sealing root, and the ring installed.
- `outbox_lacks`: the outbox rows a reconcile's drain finds the journal lacking, and the
  journal lease it takes."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import struct
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from server.core import audit_keys, cell, secrets_at_rest
from server.core import governance_journal_store as journal_store
from server.core.audit_keys import AuditKey
from server.core.governance_journal_store import BucketStore, JournalUnavailable
from server.settings import settings

DEPLOYMENT = "acme-deployment"
SEALING = "s" * 40


class AuditKeyRing:
    def __init__(self) -> None:
        self.private: dict[str, Ed25519PrivateKey] = {}
        self.keys: dict[str, AuditKey] = {}
        self.active_kid = ""
        self.gone: set[str] = set()

    def add(self, kid: str, *, activate: bool = True) -> AuditKey:
        """A new key; with `activate` False it is made but signs only later, as a rotation's
        key does until its activation time."""
        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        activate_at = datetime(2026, 1, 1) + timedelta(days=len(self.keys))
        key = AuditKey(kid, public, activate_at, None)
        self.private[kid], self.keys[kid] = private, key
        if activate:
            self.active_kid = kid
        return key

    def vkey(self, kid: str) -> str:
        return audit_keys.vkey(self.keys[kid].public_key)

    async def sign_note(self, body: str, *, kids: Sequence[str] | None = None) -> str:
        return self.note(body, kids=kids)

    def note(self, body: str, *, kids: Sequence[str] | None = None) -> str:
        assert body.endswith("\n")
        lines = []
        for kid in kids if kids is not None else [self.active_kid]:
            if kid in self.gone:
                raise audit_keys.AuditKeyGone(kid)
            key = self.keys[kid]
            sig = self.private[kid].sign(body.encode())
            blob = struct.pack(">I", audit_keys.key_hash(key.public_key)) + sig
            lines.append(f"\u2014 {audit_keys.KEY_NAME} {base64.b64encode(blob).decode()}\n")
        return body + "\n" + "".join(lines)

    async def active(self) -> AuditKey:
        return self.keys[self.active_kid]

    async def all_keys(self) -> list[AuditKey]:
        return list(self.keys.values())

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(audit_keys, "sign_note", self.sign_note)
        monkeypatch.setattr(audit_keys, "active", self.active)
        monkeypatch.setattr(audit_keys, "keys", self.all_keys)


class MemoryJournalStore(BucketStore):
    def __init__(
        self,
        objects: dict[str, bytes] | None = None,
        *,
        read_only: bool = False,
        locked: dict[str, datetime] | None = None,
        versions: dict[str, list[bool]] | None = None,
    ) -> None:
        super().__init__(read_only=read_only)
        self.objects: dict[str, bytes] = {} if objects is None else objects
        self.locked: dict[str, datetime] = {} if locked is None else locked
        # key -> each version, oldest first: True for a delete marker
        self.versions: dict[str, list[bool]] = {} if versions is None else versions
        self.down = False  # every request fails, as an unreachable bucket does
        self.refuses_twice = True  # a bucket without create-if-absent writes over
        self.crash_after: str = ""  # raise once after the write of a key with this prefix
        self.requests: list[tuple[str, str]] = []

    def twin(self, *, read_only: bool = False) -> MemoryJournalStore:
        """Another process's store over the same bucket."""
        other = MemoryJournalStore(
            self.objects, read_only=read_only, locked=self.locked, versions=self.versions
        )
        other.refuses_twice = self.refuses_twice
        return other

    def _check(self, op: str, key: str) -> None:
        self.requests.append((op, key))
        if self.down:
            raise JournalUnavailable("bucket unreachable (EndpointConnectionError)")

    async def _put(self, key: str, data: bytes, *, locked: bool) -> bool:
        await asyncio.sleep(0)
        self._check("put", key)
        if key in self.objects and self.refuses_twice:
            return False
        self.objects[key] = data
        self.versions.setdefault(key, []).append(False)
        if locked:
            self.locked[key] = datetime.now(UTC)
        if self.crash_after and key.startswith(self.crash_after):
            self.crash_after = ""
            raise RuntimeError("killed after " + key)
        return True

    async def _exists(self, key: str) -> bool:
        self._check("head", key)
        return key in self.objects

    async def _get(self, key: str) -> bytes | None:
        self._check("get", key)
        return self.objects.get(key)

    async def _get_tagged(self, key: str) -> tuple[bytes, str] | None:
        self._check("get", key)
        data = self.objects.get(key)
        return None if data is None else (data, hashlib.sha256(data).hexdigest())

    async def _replace(self, key: str, data: bytes, tag: str) -> bool:
        self._check("put", key)
        if key in self.locked:
            raise PermissionError(f"{key} is under object lock")
        held = self.objects.get(key)
        if held is None or hashlib.sha256(held).hexdigest() != tag:
            return False
        self.objects[key] = data
        self.versions[key] = [False]  # the earlier versions are deleted after it
        return True

    async def _list(self, prefix: str) -> list[str]:
        self._check("list", prefix)
        return sorted(k for k in self.objects if k.startswith(prefix))

    async def _versions(self, prefix: str, *, after: str = "") -> AsyncIterator[tuple[str, bool]]:
        self._check("list", prefix)
        for key in sorted(k for k in self.versions if k.startswith(prefix) and k > after):
            for deleted in self.versions[key]:
                yield key, deleted

    async def _drop(self, key: str) -> None:
        self._check("delete", key)
        if key in self.locked:
            raise PermissionError(f"{key} is under object lock")
        self.objects.pop(key, None)
        self.versions.pop(key, None)

    def _forget(self) -> None:
        self._objects.clear()
        self._first.clear()

    def rewrite(self, key: str, data: bytes) -> None:
        """Write `key` without the condition, behind the store's back: a new version over
        the one there, which the lock keeps, or the first where none was."""
        self.objects[key] = data
        self.versions.setdefault(key, []).append(False)
        self._forget()

    def tamper(self, key: str, data: bytes) -> None:
        """Change an object's bytes in place, with no version to show it, as a store that
        keeps none would: only the notes' own checks see it."""
        self.objects[key] = data
        self._forget()

    def delete(self, key: str) -> None:
        """A delete marker over `key`, which the lock allows: the key reads as gone, and
        its versions stay."""
        del self.objects[key]
        self.versions[key].append(True)
        self._forget()

    def purge(self, key: str) -> None:
        """Every version of `key` deleted, as once its retention ended."""
        del self.objects[key]
        del self.versions[key]
        self.locked.pop(key, None)
        self._forget()


class _Tx:
    """One transaction of `JournalPg`: its writes apply at commit."""

    def __init__(self, db: JournalPg) -> None:
        self.db = db
        self.rows: dict[int, dict[str, Any]] = {}
        self.head: dict[str, Any] | None = None

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if sql == journal_store.PG_HEAD_LOCK:
            return [self.db.head_row()]
        return await self.db.fetch(sql, *args)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert sql == journal_store.PG_MOVE_HEAD, sql
        self.head = {"id": 1, "seq": args[0], "record_hash": args[1]}
        # RETURNING reads the transaction's own rows with the committed ones.
        rows = [*self.db.rows.values(), *self.rows.values()]
        return max(r["committed_at"] for r in rows)

    async def execute(self, sql: str, *args: Any) -> None:
        if sql == journal_store.PG_INSERT:
            for seq, rid, kind, committed, appended, kid, prev, rhash, note in zip(
                *args, strict=True
            ):
                if seq in self.db.rows or any(
                    str(r["record_id"]) == rid for r in self.db.rows.values()
                ):
                    raise RuntimeError("duplicate key value violates unique constraint")
                self.rows[seq] = {
                    "seq": seq,
                    "record_id": uuid.UUID(rid),
                    "kind": kind,
                    "committed_at": committed,
                    "appended_at": appended,
                    "key_id": kid,
                    "prev_hash": prev,
                    "record_hash": rhash,
                    "note": note,
                }
            if self.db.fail_insert:
                raise RuntimeError("killed inside the append")
            return
        raise AssertionError(sql)


class JournalPg:
    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}
        self.head: dict[str, Any] = {"id": 1, "seq": 0, "record_hash": bytes(32)}
        self.keys: dict[str, str] = {}
        self.lock = asyncio.Lock()
        self.fail_insert = False
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise OSError("connection refused")

    def last(self) -> list[dict[str, Any]]:
        """The journal's last row with the latest committed_at of its rows; none while it
        is empty."""
        if not self.rows:
            return []
        latest = max(r["committed_at"] for r in self.rows.values())
        return [self.rows[max(self.rows)] | {"committed_at": latest}]

    def head_row(self) -> dict[str, Any]:
        """The head row as the statements read it."""
        return {"row_seq": self.head["seq"], "row_hash": self.head["record_hash"]}

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Tx]:
        self._check()
        async with self.lock:
            tx = _Tx(self)
            yield tx
            self.rows.update(tx.rows)
            if tx.head is not None:
                self.head = tx.head

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self._check()
        await asyncio.sleep(0)
        if sql == journal_store.PG_HEAD:
            return self.last()
        if sql == journal_store.PG_HEAD_CHECK:
            # One read of both, as one statement's snapshot sees them.
            last = self.last() or [
                dict.fromkeys(("seq", "record_hash", "appended_at", "committed_at"))
            ]
            return [self.head_row() | last[0]]
        if sql == journal_store.PG_HELD:
            wanted = {str(i) for i in args[0]}
            return [
                {"record_id": r["record_id"]}
                for r in self.rows.values()
                if str(r["record_id"]) in wanted
            ]
        if sql == journal_store.PG_READ:
            first, last, limit = args
            return [self.rows[s] for s in sorted(self.rows) if first <= s <= last][:limit]
        if sql == journal_store.PG_CONTROL:
            kinds = journal_store.CONTROL_KINDS
            return [self.rows[s] for s in sorted(self.rows) if self.rows[s]["kind"] in kinds]
        if sql == journal_store.PG_KEY_PERIODS:
            return [{"period": period} for period in sorted(self.keys)]
        raise AssertionError(sql)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self._check()
        if sql == journal_store.PG_KEY_READ:
            return self.keys.get(args[0])
        raise AssertionError(sql)

    async def execute_in_transaction(self, sql: str, *args: Any) -> None:
        self._check()
        if sql == journal_store.PG_KEY_INSERT:
            self.keys.setdefault(args[0], args[1])
            return
        if sql == journal_store.PG_KEY_DELETE:
            self.keys.pop(args[0], None)
            return
        raise AssertionError(sql)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from server.core import pg

        for name in ("fetch", "fetchrow", "fetchval", "execute_in_transaction", "transaction"):
            monkeypatch.setattr(pg, name, getattr(self, name))


def journal_env(monkeypatch: pytest.MonkeyPatch) -> AuditKeyRing:
    """A deployment id, a sealing root with no previous one, and a ring with one active key
    `ak-1`, installed."""
    monkeypatch.setattr(cell, "_deployment_id", DEPLOYMENT)
    monkeypatch.setattr(settings, "sealing_secret", SEALING)
    for name in ("sealing_secret_previous", "sealing_kms_key", "sealing_kms_command"):
        monkeypatch.setattr(settings, name, "")
    secrets_at_rest._reset_for_tests()
    journal_store._reset_for_tests()
    ring = AuditKeyRing()
    ring.add("ak-1")
    ring.install(monkeypatch)
    return ring


def outbox_lacks(monkeypatch: pytest.MonkeyPatch, rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """A ClickHouse outbox whose rows the journal lacks are `rows`
    (`journal_replay._missing_rows`), and a journal lease an applied drain takes at once:
    the names of the leases taken."""
    from server.cli import journal_replay
    from server.core import governance_journal, leases

    taken: list[str] = []

    async def missing(st: Any, *, in_pg: bool, ch: Any) -> list[Mapping[str, Any]]:
        return list(rows)

    @contextlib.asynccontextmanager
    async def lease(name: str, *, ttl_s: float) -> AsyncIterator[None]:
        taken.append(name)
        yield

    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(journal_replay, "_missing_rows", missing)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    return taken


def outbox_row(
    committed_at: datetime,
    *,
    body: dict[str, Any] | None = None,
    record_id: str | None = None,
    kind: str = "memory.delete",
    actor: str = "alice@example.com",
    user_id: str = "-",
) -> dict[str, Any]:
    """An outbox row as `governance_outbox.read_since` returns it."""
    import json

    return {
        "record_id": record_id or str(uuid.uuid4()),
        "committed_at": committed_at,
        "org": "acme",
        "namespace": "team",
        "kind": kind,
        "effect": "restrictive",
        "filed_on": "namespace",
        "change_id": "req-1",
        "actor": actor,
        "config_generation": "",
        "agent": "-",
        "user_id": user_id,
        "session_id": "-",
        "body": json.dumps(body if body is not None else {"keys": ["k1"]}),
    }


def restore_row(
    ring: AuditKeyRing,
    point: datetime,
    *,
    ended: datetime | None = None,
    body: dict[str, Any] | None = None,
    kid: str | None = None,
) -> dict[str, Any]:
    """A `restore.reconciled` outbox row as `loom reconcile --apply` writes it: a run to
    `point` that ended at `ended` (now), its note signed by `kid` (the ring's active key),
    then its body updated with `body`."""
    import json

    from server.core import governance_journal
    from server.core.datetimes import iso_utc_ms
    from server.insights.domain import audit_chain as chain

    run_id, ended = str(uuid.uuid4()), ended or datetime.now(UTC)
    text = chain.mark_text(run_id, chain.epoch(point), chain.epoch(ended))
    signed = {
        "run_id": run_id,
        "points": [["clickhouse", iso_utc_ms(point)]],
        "reconciled_at": iso_utc_ms(ended),
        "note": ring.note(text, kids=[kid or ring.active_kid]),
        "key_id": kid or ring.active_kid,
    }
    record_id = governance_journal.stable_record_id("restore.reconciled", run_id)
    row = outbox_row(datetime.now(UTC), kind="restore.reconciled", record_id=record_id)
    row["body"] = json.dumps({**signed, **(body or {})})
    return {**row, "org": "", "namespace": "", "filed_on": "deployment"}


def genesis_pending(
    ring: AuditKeyRing,
    *,
    store: str = "bucket",
    at: datetime | None = None,
    coverage_start: str = "2026-03-01T09:58:00.000000Z",
    previous_store: Mapping[str, Any] | None = None,
) -> journal_store.Pending:
    """The genesis the drainer appends, naming every key of `ring` and the store the
    deployment journalled to before, if any."""
    body = {
        "coverage_start": coverage_start,
        "outbox_migration": 279,
        "store": store,
        "failure_domain": "zone-b",
        "current_kid": ring.active_kid,
        "keys": [
            {
                "kid": k.kid,
                "public_key": base64.b64encode(k.public_key).decode(),
                "retired_at": None,
            }
            for k in ring.keys.values()
        ],
        "previous_store": previous_store,
    }
    start = at or datetime(1970, 1, 1, tzinfo=UTC)
    return journal_store.control("genesis", journal_store.genesis_id(), start, body)


def rotation_pending(ring: AuditKeyRing, old: str, new: str) -> journal_store.Pending:
    body = {
        "kid": new,
        "public_key": base64.b64encode(ring.keys[new].public_key).decode(),
        "previous_kid": old,
        "from_seq": None,
        "compromised_after": None,
    }
    at = datetime(1970, 1, 1, tzinfo=UTC)
    return journal_store.control("rotation", journal_store.rotation_id(new), at, body)


class Clock:
    """`governance_journal_store._now`, moved by the test."""

    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Clock:
        monkeypatch.setattr(journal_store, "_now", self)
        return self
