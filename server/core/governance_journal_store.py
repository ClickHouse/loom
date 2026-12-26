"""The governance journal: the signed, append-only store the outbox drains into.

Each record is a signed note (`audit_keys.sign_note`) whose text is

    loom/governance-journal/<deployment id>
    seq <n>
    prev <base64 of SHA-256 over record n-1's note bytes; 32 zero bytes for record 1>
    appended_at <RFC 3339 UTC, microseconds>
    record <canonical JSON, one line>

then a blank line and one signature line per key. `seq` is contiguous from 1, and record 1
is the genesis. The record holds the outbox row's columns, its body parsed, with each value
of a `SEALED_KEYS` key, at any depth, sealed under the data key of the append's month
(`s1:<YYYY-MM>:<base64url(nonce, AES-256-GCM)>`); once that key is destroyed the value no
longer opens, while the chain still verifies.

Two stores hold it. On the document bucket, under its own root beside the originals'
(`object_store.journal_root`): `seq/<n>` objects of up to NOTES_PER_OBJECT consecutive
notes, each written once, create-if-absent, under compliance-mode object lock, so a
verification takes a second version or a delete marker for a write over it; then an
`id/<record id>` marker per record and a `control/<seq>-<object>` marker per genesis,
coverage and rotation record. On Postgres:
`loom.governance_journal`, appended under a lock on its head row, with triggers that refuse
an update, a delete and a truncate; the chain ends at its last row, and a head row that
disagrees is a fault. Either way a writer killed mid-append leaves no hole: the bucket's
next object number is taken whole or not at all, and Postgres rolls back.

Only the drainer appends (`server/workers/governance_journal_drainer.py`), under the
journal lease; docs/architecture/governance-journal.md describes the chain and the stores.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, NamedTuple, Protocol

from server.core import audit_keys, cell, object_store, pg
from server.core import governance_journal as journal
from server.core.datetimes import as_aware_utc
from server.core.errors import BackendUnavailableError
from server.core.secrets_at_rest import SealingUnavailable, seal, unseal
from server.settings import settings

log = logging.getLogger(__name__)

StoreKind = Literal["bucket", "postgres"]
VerifyReason = Literal[
    "gap",
    "prev_hash",
    "signature",
    "unknown_key",
    "compromised_key",
    "appended_at_decreased",
    "record_id_mismatch",
    "malformed",
    "no_genesis",
    "overwritten",
]

ORIGIN_PREFIX: Final = "loom/governance-journal/"
CONTROL_KINDS: Final = frozenset({"genesis", "coverage", "rotation"})
ZERO_HASH: Final = bytes(32)
# not a setting: a bound on one bucket object's size, about 64 notes of a few KB
NOTES_PER_OBJECT: Final = 64
# not a setting: bucket requests one call keeps in flight (marker writes, `holds`)
MARKER_BATCH: Final = 16
# not a setting: records one verification page holds; a verification reads every page
VERIFY_PAGE: Final = 1_000
# How far before a replay start the anchor record was appended: covers the skew between
# the drainer's clock and the clock that stamps committed_at.
ANCHOR_SLACK: Final = timedelta(hours=1)
DATA_KEY_PURPOSE: Final = "governance_journal_data_key"
# Where the bucket keeps the month data keys, outside the object lock.
DATA_KEYS: Final = "keys/data/"
SEALED_PREFIX: Final = "s1:"
_TOKEN: Final = re.compile(r"s1:(\d{4}-\d{2}):([A-Za-z0-9_-]+={0,2})")
_NONCE_BYTES: Final = 12
_TIME_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
# not a setting: parsed bucket objects one process keeps; objects never change
_OBJECT_CACHE: Final = 64
# not a setting: the first record numbers of bucket objects one process keeps, which a read
# from a record bisects over
_FIRST_CACHE: Final = 4_096
# not a setting: how long a writer waits on an object number another write holds open
_CONFLICT_TRIES: Final = 20
_CONFLICT_WAIT_S: Final = 0.1  # not a setting: the pause between those tries
# not a setting: how long a read-only bucket store keeps the key history it read, so
# it sees another process's rotation within that time
HISTORY_TTL_S: Final = 60.0


class JournalUnavailable(BackendUnavailableError):
    """The journal store did not answer or refused; the text names the store and the
    error's class, never a host or a key."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="governance_journal_unavailable", retry_after_s=5)


class JournalFault(JournalUnavailable):
    """The store answered and shows its chain written over, removed or out of order: no
    outage, and nothing appends until it is repaired. The text names the object or row that
    shows it; `loom governance-journal export` names the first record it breaks."""


class JournalReadOnly(RuntimeError):
    """An append, a repair or a data key write on a store opened read-only."""


class DataKeyDestroyed(Exception):
    """A sealed value whose month data key no longer exists."""

    def __init__(self, period: str) -> None:
        super().__init__(f"the governance journal data key of {period} was destroyed")
        self.period = period


@dataclass(frozen=True)
class Head:
    seq: int
    object: int  # bucket: the seq/ object holding the head record; postgres: seq
    record_hash: bytes  # SHA-256 of the head note's bytes
    appended_at: datetime
    # The latest committed_at of any record the journal holds, the drainer's watermark: a
    # straggler appended last has an earlier one than the records before it.
    committed_at: datetime | None


@dataclass(frozen=True)
class StoredRecord:
    seq: int  # 0 for a pending record of an outbox row
    record_id: str
    note: bytes  # the signed note as stored
    prev_hash: bytes  # hash of record seq-1 as stored (record 1: 32 zero bytes)
    key_id: str  # the first signature line's key id
    kind: str
    effect: Literal["restrictive", "widening"]
    org: str
    namespace: str
    filed_on: Literal["namespace", "org", "deployment"]
    committed_at: datetime
    appended_at: datetime
    body: bytes  # the record's canonical JSON, sealed values as s1: tokens


@dataclass(frozen=True)
class KeyEntry:
    kid: str
    public_key: bytes
    from_seq: int  # 1 for the genesis keys, else the rotation record's from_seq
    compromised_after: int | None  # the last trusted seq of a key rotated for compromise


@dataclass(frozen=True)
class KeyHistory:
    entries: tuple[KeyEntry, ...] = ()  # the genesis keys, then one per rotation, in order
    records: tuple[StoredRecord, ...] = ()  # the genesis and rotation records

    def current_kid(self) -> str:
        """The key a new record is signed under: the last entry's."""
        if not self.entries:
            raise LookupError("the governance journal has no genesis")
        return self.entries[-1].kid

    def kid_for(self, seq: int) -> str | None:
        """The key record `seq` is signed under: the last entry from at or before it."""
        found = None
        for entry in self.entries:
            if entry.from_seq <= seq:
                found = entry.kid
        return found

    def entry(self, kid: str) -> KeyEntry | None:
        return next((e for e in reversed(self.entries) if e.kid == kid), None)


@dataclass(frozen=True)
class Pending:
    """A record before the store appends it: unsealed, with no seq."""

    record_id: str
    committed_at: datetime
    record: Mapping[str, Any]

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Pending:
        """An outbox row, as `governance_outbox.read_since` returns it."""
        committed_at = as_aware_utc(row["committed_at"])
        record = {
            "record_id": str(row["record_id"]),
            "committed_at": format_time(committed_at),
            "org": str(row["org"]),
            "namespace": str(row["namespace"]),
            "kind": str(row["kind"]),
            "effect": str(row["effect"]),
            "filed_on": str(row["filed_on"]),
            "change_id": str(row["change_id"]),
            "actor": str(row["actor"]),
            "config_generation": str(row["config_generation"]),
            "agent": str(row["agent"]),
            "user_id": str(row["user_id"]),
            "session_id": str(row["session_id"]),
            "body": json.loads(row["body"]),
        }
        return cls(str(row["record_id"]), committed_at, record)


def first_of_each(items: Iterable[Pending]) -> list[Pending]:
    """Each record id's first item, in order: what each store's `append` keeps of a batch.
    A batch can hold several outbox rows of one id, and the rows of an erasure receipt
    carry different bodies. The Postgres outbox keeps an id's first row (`ON CONFLICT
    (org, record_id) DO NOTHING`), and the saga's receipt counts on that first body."""
    first: dict[str, Pending] = {}
    for p in items:
        first.setdefault(p.record_id, p)
    return list(first.values())


def control(kind: str, record_id: str, committed_at: datetime, body: Mapping[str, Any]) -> Pending:
    """A genesis, coverage or rotation record: restrictive, filed on the deployment."""
    record = {
        "record_id": record_id,
        "committed_at": format_time(committed_at),
        "org": "",
        "namespace": "",
        "kind": kind,
        "effect": "restrictive",
        "filed_on": "deployment",
        "change_id": "",
        "actor": "",
        "config_generation": "",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "body": dict(body),
    }
    return Pending(record_id, as_aware_utc(committed_at), record)


def genesis_id() -> str:
    return str(uuid.uuid5(journal.OUTBOX_NS, "genesis:" + cell.deployment_id()))


def coverage_id(since: int) -> str:
    return str(uuid.uuid5(journal.OUTBOX_NS, f"coverage:{since}"))


def rotation_id(kid: str) -> str:
    return str(uuid.uuid5(journal.OUTBOX_NS, "rotation:" + kid))


@dataclass(frozen=True)
class Appended:
    """What one `append` wrote: the head after it, and the items it appended, in order. An
    item the store held already, or another writer appended meanwhile, is not among them."""

    head: Head | None
    items: tuple[Pending, ...] = ()


class Fault(NamedTuple):
    """A fault the store itself shows, before any note is read."""

    seq: int  # the record the chain breaks at
    reason: VerifyReason
    shown_by: str  # the bucket object or the table row that shows it


@dataclass(frozen=True)
class Verification:
    ok: bool
    first: int  # the range checked
    last: int
    broken_seq: int | None = None  # the first record that fails, None when ok
    broken_record: str = ""  # its record id, '' when ok
    reason: VerifyReason | Literal[""] = ""
    shown_by: str = ""  # for a fault the store shows (Fault), what shows it

    @property
    def at(self) -> str:
        """The first fault's place for a reader: "record 2 (<record id>)", or for a fault
        the store shows "record 2 (seq/00000000000000000002)"."""
        named = self.broken_record or self.shown_by
        return f"record {self.broken_seq}" + (f" ({named})" if named else "")


# -- the note ------------------------------------------------------------------------------


def format_time(value: datetime) -> str:
    """RFC 3339 in UTC with microseconds: 2026-03-01T10:00:00.000000Z."""
    return as_aware_utc(value).strftime(_TIME_FORMAT)


def parse_time(text: str) -> datetime:
    return datetime.strptime(text, _TIME_FORMAT).replace(tzinfo=UTC)


def origin() -> str:
    return ORIGIN_PREFIX + cell.deployment_id()


def note_text(seq: int, prev: bytes, appended_at: datetime, record_json: str) -> str:
    """A record's note text, before its signatures; it ends in a newline."""
    return (
        f"{origin()}\nseq {seq}\nprev {base64.b64encode(prev).decode()}\n"
        f"appended_at {format_time(appended_at)}\nrecord {record_json}\n"
    )


@dataclass(frozen=True)
class ParsedNote:
    origin: str
    seq: int
    prev: bytes
    appended_at: datetime
    record_json: str
    record: dict[str, Any]
    text: str  # the signed text
    signers: tuple[int, ...]  # each signature line's key hash, in order


def parse_note(note: str) -> ParsedNote:
    """The parts of a stored note; ValueError for one that is not a journal note."""
    split = note.find("\n\n")
    if split < 0 or not note.endswith("\n"):
        raise ValueError("no signature block")
    text, block = note[: split + 1], note[split + 2 :]
    lines = text[:-1].split("\n")
    if len(lines) != 5 or not lines[0].startswith(ORIGIN_PREFIX):
        raise ValueError("not a journal note")
    fields = {}
    for line, name in zip(lines[1:], ("seq", "prev", "appended_at", "record"), strict=True):
        label, _, value = line.partition(" ")
        if label != name:
            raise ValueError(f"no {name} line")
        fields[name] = value
    try:
        prev = base64.b64decode(fields["prev"], validate=True)
        record = json.loads(fields["record"])
        seq = int(fields["seq"])
        appended_at = parse_time(fields["appended_at"])
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"a field does not parse: {type(e).__name__}") from None
    if not isinstance(record, dict) or len(prev) != 32 or seq < 1:
        raise ValueError("a field is out of range")
    signers = []
    for line in block[:-1].split("\n"):
        name, _, encoded = line.removeprefix(audit_keys.SIG_PREFIX).partition(" ")
        if not line.startswith(audit_keys.SIG_PREFIX) or not name:
            raise ValueError("a signature line does not parse")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except binascii.Error:
            raise ValueError("a signature line does not parse") from None
        if len(raw) < 5:
            raise ValueError("a signature line does not parse")
        if name == audit_keys.KEY_NAME:
            signers.append(int.from_bytes(raw[:4], "big"))
    return ParsedNote(
        lines[0], seq, prev, appended_at, fields["record"], record, text, tuple(signers)
    )


def _stored(
    note: str,
    *,
    seq: int,
    record_id: str | None = None,
    key_id: str = "",
    prev_hash: bytes | None = None,
) -> StoredRecord:
    """A note as a StoredRecord. One that does not parse keeps the given fields and an
    empty record, so `verify` reports it as malformed rather than a read failing."""
    try:
        parsed = parse_note(note)
    except ValueError:
        never = datetime.min.replace(tzinfo=UTC)
        return StoredRecord(
            seq=seq,
            record_id=record_id or "",
            note=note.encode(),
            prev_hash=prev_hash or b"",
            key_id=key_id,
            kind="",
            effect="restrictive",
            org="",
            namespace="",
            filed_on="deployment",
            committed_at=never,
            appended_at=never,
            body=b"",
        )
    rec = parsed.record
    try:
        committed_at = parse_time(str(rec.get("committed_at")))
    except ValueError:
        committed_at = datetime.min.replace(tzinfo=UTC)
    return StoredRecord(
        seq=seq,
        record_id=str(rec.get("record_id", "")) if record_id is None else record_id,
        note=note.encode(),
        prev_hash=parsed.prev if prev_hash is None else prev_hash,
        key_id=key_id,
        kind=str(rec.get("kind", "")),
        effect="widening" if rec.get("effect") == "widening" else "restrictive",
        org=str(rec.get("org", "")),
        namespace=str(rec.get("namespace", "")),
        filed_on=_FILED_ON.get(str(rec.get("filed_on")), "deployment"),
        committed_at=committed_at,
        appended_at=parsed.appended_at,
        body=parsed.record_json.encode(),
    )


# A record's filing scope as stored; any other value reads as the deployment's.
_FILED_ON: Final[Mapping[str, Literal["namespace", "org", "deployment"]]] = {
    "namespace": "namespace",
    "org": "org",
}


def control_body(record: StoredRecord) -> dict[str, Any]:
    """The body of a genesis, coverage or rotation record, which holds no sealed value."""
    parsed = json.loads(record.body)
    body = parsed.get("body") if isinstance(parsed, dict) else None
    if not isinstance(body, dict):
        raise ValueError(f"governance journal record {record.seq} has no body")
    return body


# -- sealing -------------------------------------------------------------------------------


def _left_plain(value: Any) -> bool:
    return value is None or value in ("-", "") or value == [] or value == {}


def seal_record(record: Mapping[str, Any], *, key: bytes, period: str) -> dict[str, Any]:
    """`record` with the value of every SEALED_KEYS key, at any depth, as one s1: token
    under `key`, bound to the record id and the key's name."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    aead = AESGCM(key)
    record_id = str(record["record_id"])

    def token(name: str, value: Any) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        data = journal.dumps(value).encode("utf-8", "surrogatepass")
        sealed = aead.encrypt(nonce, data, f"{record_id}\n{name}".encode())
        return f"{SEALED_PREFIX}{period}:{base64.urlsafe_b64encode(nonce + sealed).decode()}"

    def walk(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                k: token(k, v) if k in journal.SEALED_KEYS and not _left_plain(v) else walk(v)
                for k, v in value.items()
            }
        if isinstance(value, list | tuple):
            return [walk(v) for v in value]
        return value

    return dict(walk(record))


def _periods(value: Any, out: set[str]) -> set[str]:
    if isinstance(value, dict):
        for k, v in value.items():
            if k in journal.SEALED_KEYS and isinstance(v, str) and (m := _TOKEN.fullmatch(v)):
                out.add(m[1])
            else:
                _periods(v, out)
    elif isinstance(value, list):
        for v in value:
            _periods(v, out)
    return out


def open_record(record: Mapping[str, Any], keys: Mapping[str, bytes]) -> dict[str, Any]:
    """`record` with each s1: token opened under its month's key in `keys`; ValueError
    naming the record for a token that does not open."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    record_id = str(record.get("record_id", ""))

    def opened(name: str, text: str) -> Any:
        m = _TOKEN.fullmatch(text)
        if m is None:
            return text
        raw = base64.urlsafe_b64decode(m[2])
        try:
            plain = AESGCM(keys[m[1]]).decrypt(
                raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], f"{record_id}\n{name}".encode()
            )
        except (InvalidTag, ValueError):
            raise ValueError(
                f"governance journal record {record_id}: {name} does not open"
            ) from None
        return json.loads(plain.decode("utf-8", "surrogatepass"))

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: opened(k, v) if k in journal.SEALED_KEYS and isinstance(v, str) else walk(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return dict(walk(record))


def new_data_key() -> str:
    """A fresh month data key, sealed for storage."""
    return seal(DATA_KEY_PURPOSE, base64.b64encode(os.urandom(32)).decode())


def opened_data_key(sealed: str) -> bytes:
    """A stored month data key, opened; JournalUnavailable when no root opens it."""
    try:
        text = unseal(DATA_KEY_PURPOSE, sealed, warn=False)
    except SealingUnavailable as e:
        raise JournalUnavailable("the sealing root is not available") from e
    if not text:
        raise JournalUnavailable("a journal data key does not open under the sealing roots")
    return base64.b64decode(text)


class DataKeys(Protocol):
    """What opens a sealed value: a store, or a reader that keeps the keys it read."""

    async def existing_data_key(self, period: str) -> bytes | None: ...


async def open_body(st: DataKeys, record: StoredRecord) -> dict[str, Any]:
    """The record's JSON with each sealed value opened; DataKeyDestroyed for a month
    whose key no longer exists. A pending record (seq 0) is returned as it is."""
    parsed = json.loads(record.body)
    if record.seq == 0:
        return dict(parsed)
    keys: dict[str, bytes] = {}
    for period in sorted(_periods(parsed, set())):
        key = await st.existing_data_key(period)
        if key is None:
            raise DataKeyDestroyed(period)
        keys[period] = key
    return open_record(parsed, keys)


# -- the stores ----------------------------------------------------------------------------


class JournalStore(Protocol):
    kind: StoreKind
    shown: str  # names the store for a reader; never a host or a key

    async def ping(self) -> None: ...
    async def head(self) -> Head | None: ...
    async def holds(self, record_ids: Collection[str]) -> set[str]: ...
    async def append(
        self, items: Sequence[Pending], *, kids: Sequence[str] | None = None
    ) -> Appended: ...
    async def repair(self) -> int: ...
    # Records first..last in seq order; with `last` None, every record through the head.
    def read(self, first: int = 1, last: int | None = None) -> AsyncIterator[StoredRecord]: ...
    # Where the store shows a record from `first` on written over, removed or cut off the
    # chain's end; None when it shows none.
    async def overwritten(self, first: int) -> Fault | None: ...
    async def genesis(self) -> StoredRecord | None: ...
    async def key_history(self, *, fresh: bool = False) -> KeyHistory: ...
    async def coverage(self) -> list[StoredRecord]: ...
    async def data_key_for_seal(self, period: str) -> bytes: ...
    async def existing_data_key(self, period: str) -> bytes | None: ...
    async def data_key_periods(self) -> list[str]: ...
    async def destroy_data_key(self, period: str) -> None: ...


def _key_entry(stated: Mapping[str, Any], from_seq: int) -> KeyEntry:
    return KeyEntry(str(stated["kid"]), base64.b64decode(stated["public_key"]), from_seq, None)


class _Compromised(NamedTuple):
    """What a rotation for compromise marks: the key it replaces, and that key's last
    trusted seq."""

    previous_kid: str
    last_trusted: int


def _stated_keys(record: StoredRecord) -> tuple[list[KeyEntry], _Compromised | None]:
    """The keys a genesis or rotation record introduces, and what a rotation for compromise
    marks. KeyError, TypeError or ValueError for a body that does not state them."""
    body = control_body(record)
    if record.kind == "genesis":
        current = str(body["current_kid"])
        keys = sorted(body["keys"], key=lambda k: k["kid"] == current)
        return [_key_entry(k, 1) for k in keys], None
    marked = None
    if body.get("compromised_after") is not None:
        marked = _Compromised(str(body.get("previous_kid") or ""), int(body["compromised_after"]))
    return [_key_entry(body, int(body.get("from_seq") or record.seq))], marked


def history_of(records: Sequence[StoredRecord]) -> KeyHistory:
    """The key history the genesis and rotation records in `records` state: the genesis
    keys from record 1 (its current key last), then each rotation's key from its
    from_seq. A rotation for compromise marks the key it replaces. A record whose body does
    not state its keys is left out, as one whose note does not parse is, so the history's
    check fails (no_genesis, or unknown_key for what that key signed)."""
    entries: list[KeyEntry] = []
    kept: list[StoredRecord] = []
    for record in sorted(records, key=lambda r: r.seq):
        if record.kind not in ("genesis", "rotation"):
            continue
        try:
            stated, marked = _stated_keys(record)
        except (KeyError, TypeError, ValueError):
            continue
        kept.append(record)
        if marked is not None:
            entries = [
                replace(e, compromised_after=marked.last_trusted)
                if e.kid == marked.previous_kid
                else e
                for e in entries
            ]
        entries += stated
    return KeyHistory(tuple(entries), tuple(kept))


async def _build_notes(
    items: Sequence[Pending],
    *,
    seq: int,
    prev: bytes,
    appended_at: datetime,
    kids: Sequence[str] | None,
    history: KeyHistory,
    data_key: bytes,
) -> list[tuple[Pending, str, str]]:
    """(item, signed note, first signer's kid) for each item from record `seq` on, chained
    from `prev`. With `kids` None a genesis is signed under the key it names current and
    any other record under the history's current key."""
    period = appended_at.strftime("%Y-%m")
    out: list[tuple[Pending, str, str]] = []
    for n, item in enumerate(items, start=seq):
        record = dict(item.record)
        if record.get("kind") == "rotation" and isinstance(record.get("body"), Mapping):
            body = dict(record["body"])
            if body.get("from_seq") is None:
                body["from_seq"] = n  # the rotation record is the new key's first
            record["body"] = body
        signers = list(kids) if kids is not None else None
        if signers is None:
            if record.get("kind") == "genesis":
                signers = [str(record["body"]["current_kid"])]
            else:
                signers = [history.current_kid()]
        sealed = seal_record(record, key=data_key, period=period)
        text = note_text(n, prev, appended_at, journal.dumps(sealed))
        note = await audit_keys.sign_note(text, kids=signers)
        out.append((item, note, signers[0]))
        prev = hashlib.sha256(note.encode()).digest()
        if record.get("kind") == "genesis":
            history = history_of([_stored(note, seq=n)])
    return out


def _now() -> datetime:
    return datetime.now(UTC)


def _error_name(e: BaseException) -> str:
    """The class of what failed, or the store's error code: never its text."""
    cause = e.__cause__ if isinstance(e, BackendUnavailableError) and e.__cause__ else e
    code = str((getattr(cause, "response", None) or {}).get("Error", {}).get("Code", ""))
    return code or type(cause).__name__


def reason(e: BaseException) -> str:
    """The store failure as a reader is told it: "bucket unreachable
    (EndpointConnectionError)"; never a host."""
    if isinstance(e, JournalUnavailable):
        return e.message
    if isinstance(e, audit_keys.AuditKeyUnavailable):
        return "the audit key is not available"
    if isinstance(e, object_store.ObjectStoreError):
        return f"bucket unreachable ({_error_name(e)})"
    return f"{configured() or 'store'} unreachable ({_error_name(e)})"


@dataclass(frozen=True)
class _Object:
    """One parsed `seq/` object: its records, and the latest committed_at of any record
    up to its last (its `committed-max` header line; None when the line is not there)."""

    records: tuple[StoredRecord, ...]
    committed_max: datetime | None


def _bounded_put[K, V](cache: dict[K, V], key: K, value: V, bound: int) -> None:
    """`cache[key] = value`, dropping the oldest entry first once `cache` holds `bound`.
    A store's own map, not a `TtlCache`, which is one module-level map a process shares:
    a parsed object names its signers by the key history of the store that read it."""
    if key not in cache and len(cache) >= bound:
        del cache[next(iter(cache))]
    cache[key] = value


def _seq_key(n: int) -> str:
    """The key of bucket object `n`."""
    return f"seq/{n:020d}"


class BucketStore:
    """The journal on the document bucket."""

    kind: StoreKind = "bucket"
    shown = "bucket journal (document bucket)"

    def __init__(self, *, read_only: bool = False) -> None:
        self.read_only = read_only
        self._head: Head | None = None
        self._head_read = False
        self._probed = False
        self._history: KeyHistory | None = None
        self._history_at = 0.0
        self._objects: dict[int, _Object] = {}  # at most _OBJECT_CACHE
        self._first: dict[int, int] = {}  # object -> its first seq, at most _FIRST_CACHE
        self._kids: dict[int, str] = {}  # key hash -> kid, from the history
        self._last_absent: set[str] = set()
        self._seal_keys: dict[str, bytes] = {}

    # The object I/O, one method per request kind (the unit fixture keeps them in memory).

    def _loc(self, key: str) -> object_store.Location:
        return object_store.journal_location(key)

    async def _put(self, key: str, data: bytes, *, locked: bool) -> bool:
        until = _now() + timedelta(days=settings.governance_journal_object_lock_days)
        async with object_store.transfer() as lease:
            return await object_store.put_if_absent(
                self._loc(key), data, retain_until=until if locked else None, lease=lease
            )

    async def _exists(self, key: str) -> bool:
        return await object_store.exists(self._loc(key))

    async def _get(self, key: str) -> bytes | None:
        return await object_store.read(self._loc(key))

    async def _get_tagged(self, key: str) -> tuple[bytes, str] | None:
        return await object_store.read_tagged(self._loc(key))

    async def _replace(self, key: str, data: bytes, tag: str) -> bool:
        async with object_store.transfer() as lease:
            if not await object_store.put_if_match(self._loc(key), data, tag, lease=lease):
                return False
        await object_store.delete_noncurrent(self._loc(key))
        return True

    async def _list(self, prefix: str) -> list[str]:
        loc = self._loc(prefix)
        root = self._loc("").key
        return [k.removeprefix(root) for k in await object_store.keys_under(loc.bucket, loc.key)]

    async def _drop(self, key: str) -> None:
        await object_store.delete_versions(self._loc(key))

    async def _versions(self, prefix: str, *, after: str = "") -> AsyncIterator[tuple[str, bool]]:
        """(key, whether a delete marker) of every version under `prefix` after `after`."""
        loc = self._loc(prefix)
        root = self._loc("").key
        marker = root + after if after else ""
        async for page in object_store.versions_under(loc.bucket, loc.key, after=marker):
            for key, deleted in page:
                yield key.removeprefix(root), deleted

    # The interface.

    def _writable(self) -> None:
        if self.read_only:
            raise JournalReadOnly("the governance journal store is open read-only")

    async def ping(self) -> None:
        await self._exists(_seq_key(1))
        if self._probed or self.read_only:
            return
        probe = f"probe/{uuid.uuid4().hex}"
        first = await self._put(probe, b"", locked=False)
        second = await self._put(probe, b"", locked=False)
        await self._drop(probe)
        if not first or second:
            raise JournalUnavailable("the bucket does not refuse a second create-if-absent write")
        self._probed = True

    def _keep(self, n: int, obj: _Object) -> None:
        _bounded_put(self._objects, n, obj, _OBJECT_CACHE)
        if obj.records:
            _bounded_put(self._first, n, obj.records[0].seq, _FIRST_CACHE)

    async def _object(self, n: int) -> _Object | None:
        """Object `n`, None when it does not exist."""
        if n in self._objects:
            return self._objects[n]
        data = await self._get(_seq_key(n))
        if data is None:
            return None
        obj = self._parse_object(n, data)
        self._keep(n, obj)
        return obj

    def _parse_object(self, n: int, data: bytes) -> _Object:
        text = data.decode("utf-8", "replace")
        header, _, rest = text.partition("\n\n")
        fields = dict(line.partition(" ")[::2] for line in header.split("\n"))
        first = fields.get("first-seq", "")
        # A header naming no first seq places no record: each reads as seq 0, which `verify`
        # reports as malformed, never a seq borrowed from elsewhere.
        seq = int(first) if first.isdigit() else 0
        records = []
        for i, note in enumerate(split_notes(rest) or [rest]):
            record = _stored(note, seq=seq + i if seq else 0)
            records.append(replace(record, key_id=self._kid_of(record)))
        try:
            committed_max: datetime | None = parse_time(fields.get("committed-max", ""))
        except ValueError:
            committed_max = None
        return _Object(tuple(records), committed_max)

    def _kid_of(self, record: StoredRecord) -> str:
        try:
            signers = parse_note(record.note.decode()).signers
        except ValueError:
            return ""
        if not signers:
            return ""
        return self._kids.get(signers[0], f"{audit_keys.KEY_NAME}+{signers[0]:08x}")

    async def head(self) -> Head | None:
        if self._head_read:
            return self._head
        if not await self._exists(_seq_key(1)):
            self._head, self._head_read = None, True
            return None
        hi = 2
        while await self._exists(_seq_key(hi)):
            hi *= 2
        lo = hi // 2  # exists; hi does not
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if await self._exists(_seq_key(mid)):
                lo = mid
            else:
                hi = mid
        obj = await self._object(lo)
        self._head = self._head_of(lo, obj)
        self._head_read = True
        return self._head

    @staticmethod
    def _head_of(n: int, obj: _Object | None) -> Head:
        if obj is None or not obj.records:
            raise JournalUnavailable(f"journal object {n} holds no record")
        last = obj.records[-1]
        return Head(
            seq=last.seq,
            object=n,
            record_hash=hashlib.sha256(last.note).digest(),
            appended_at=last.appended_at,
            committed_at=obj.committed_max,
        )

    async def _many(self, keys: Sequence[str]) -> list[bool]:
        out: list[bool] = []
        for i in range(0, len(keys), MARKER_BATCH):
            out += await asyncio.gather(*(self._exists(k) for k in keys[i : i + MARKER_BATCH]))
        return out

    async def _held(self, ids: Sequence[str]) -> set[str]:
        found = await self._many([f"id/{i}" for i in ids])
        return {i for i, yes in zip(ids, found, strict=True) if yes}

    async def holds(self, record_ids: Collection[str]) -> set[str]:
        ids = list(dict.fromkeys(record_ids))
        held = await self._held(ids)
        self._last_absent = set(ids) - held
        return held

    async def _mark(self, n: int, records: Sequence[StoredRecord]) -> int:
        """Write the missing markers of object `n`'s records; how many it wrote."""
        wanted = [(f"id/{r.record_id}", str(r.seq).encode()) for r in records]
        wanted += [
            (f"control/{r.seq:020d}-{n:020d}", b"") for r in records if r.kind in CONTROL_KINDS
        ]
        written = 0
        for i in range(0, len(wanted), MARKER_BATCH):
            chunk = wanted[i : i + MARKER_BATCH]
            done = await asyncio.gather(*(self._put(k, v, locked=True) for k, v in chunk))
            written += sum(done)
        return written

    async def append(
        self, items: Sequence[Pending], *, kids: Sequence[str] | None = None
    ) -> Appended:
        self._writable()
        head = await self.head()
        # The ids the `holds` read just before found absent are not asked again; each is
        # taken once, so a later append of the same ids asks.
        unknown = list(
            dict.fromkeys(p.record_id for p in items if p.record_id not in self._last_absent)
        )
        self._last_absent.difference_update(p.record_id for p in items)
        held = await self._held(unknown) if unknown else set()
        pending = [p for p in first_of_each(items) if p.record_id not in held]
        done: list[Pending] = []
        refused = 0
        while pending:
            if head is not None and head.seq < 1:  # nothing chains after a record with no place
                raise JournalFault(f"journal object {head.object} names no first record")
            batch = pending[:NOTES_PER_OBJECT]
            n = (head.object if head else 0) + 1
            seq = (head.seq if head else 0) + 1
            now = _now()
            appended_at = max(now, head.appended_at) if head else now
            history = KeyHistory() if head is None else await self.key_history()
            notes = await _build_notes(
                batch,
                seq=seq,
                prev=head.record_hash if head else ZERO_HASH,
                appended_at=appended_at,
                kids=kids,
                history=history,
                data_key=await self.data_key_for_seal(appended_at.strftime("%Y-%m")),
            )
            latest = max(p.committed_at for p in batch)
            if head is not None and head.committed_at is not None:
                latest = max(latest, head.committed_at)
            data = object_bytes(seq, latest, [note for _, note, _ in notes])
            if not await self._put(_seq_key(n), data, locked=True):
                # Another writer's object, or this one's own whose answer was lost: either
                # way it is read, its markers written, and its records dropped from here.
                log.info("governance journal: object %d was written by another writer", n)
                was = head
                head, theirs = await self._advance(head)
                # A later append of the same `holds` read asks the store for these.
                self._last_absent -= theirs
                pending = [p for p in pending if p.record_id not in theirs]
                if head == was:  # still being written: a 409 before the object shows
                    refused += 1
                    if refused >= _CONFLICT_TRIES:
                        raise JournalUnavailable(f"journal object {n} stays in another write")
                    await asyncio.sleep(_CONFLICT_WAIT_S)
                continue
            refused = 0
            obj = self._parse_object(n, data)
            self._keep(n, obj)
            await self._mark(n, obj.records)
            head = self._head_of(n, obj)
            self._head, self._head_read = head, True
            if any(r.kind in ("genesis", "rotation") for r in obj.records):
                self._history = None
            done += batch
            pending = pending[len(batch) :]
        return Appended(head, tuple(done))

    async def _advance(self, head: Head | None) -> tuple[Head | None, set[str]]:
        """Read the objects after `head` that another writer wrote, writing any marker they
        lack (create-if-absent, so one already there is left): the new head and the record
        ids they hold. Refuses an object that does not follow the one before it, which
        nothing may chain after."""
        theirs: set[str] = set()
        n = (head.object if head else 0) + 1
        while (obj := await self._object(n)) is not None:
            await self._refuse_misplaced(n)
            theirs |= {r.record_id for r in obj.records}
            await self._mark(n, obj.records)
            if any(r.kind in ("genesis", "rotation") for r in obj.records):
                self._history = None
            head = self._head_of(n, obj)
            n += 1
        self._head, self._head_read = head, True
        return head, theirs

    async def repair(self) -> int:
        """Re-read the head, then write the markers the tail lacks: walking back from the
        head object, up to two objects or the first whose markers are all there. Refuses a
        head object that does not follow the one before it: its header would set the
        watermark and the seq the next append takes."""
        self._writable()
        self._head_read, self._history = False, None
        head = await self.head()
        if head is None:
            return 0
        await self._refuse_misplaced(head.object)
        written = 0
        for n in range(head.object, max(head.object - 2, 0), -1):
            obj = await self._object(n)
            records = obj.records if obj else ()
            keys = [f"id/{r.record_id}" for r in records]
            keys += [f"control/{r.seq:020d}-{n:020d}" for r in records if r.kind in CONTROL_KINDS]
            if all(await self._many(keys)):
                break
            written += await self._mark(n, records)
        if written:
            log.info("governance journal: repaired %d markers", written)
        return written

    async def _misplaced(self, n: int) -> VerifyReason | None:
        """Why object `n` does not follow the object before it: it is not there (gap), its
        header names no first seq (malformed), or its first record is not the one after
        that object's last (gap); None when it follows. A header is only the writer's word,
        so an object written once after the head may claim records it does not hold."""
        obj = await self._object(n)
        if obj is None:
            return "gap"
        if obj.records[0].seq < 1:
            return "malformed"
        return None if obj.records[0].seq == await self._seq_after(n - 1) else "gap"

    async def _refuse_misplaced(self, n: int) -> None:
        if (why := await self._misplaced(n)) is not None:
            raise JournalFault(f"journal object {n} does not follow the one before ({why})")

    async def _object_of(self, seq: int, head: Head) -> int:
        """The object holding record `seq`: the last whose first record is at or before it,
        by the headers, which `_misplaced` checks."""
        lo, hi = 1, head.object
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if mid not in self._first:
                await self._object(mid)
            if self._first.get(mid, 0) <= seq:
                lo = mid
            else:
                hi = mid - 1
        return lo

    async def _objects_from(
        self, start: int, head: Head
    ) -> AsyncIterator[tuple[int, tuple[StoredRecord, ...]]]:
        """(n, records) of each object from `start` through the head object."""
        for n in range(start, head.object + 1):
            obj = await self._object(n)
            yield n, obj.records if obj else ()

    async def read(self, first: int = 1, last: int | None = None) -> AsyncIterator[StoredRecord]:
        """Records first..last in store order, from the object the headers place record
        `first` in. With `last` None, every record through the head object, never only up
        to the seq its header implies."""
        head = await self.head()
        if head is None:
            return
        if last is None:
            start = await self._object_of(max(first, 1), head)
            async for n, records in self._objects_from(start, head):
                for record in records:
                    # Only a record placed before `first` in the start object is skipped:
                    # one with no place (seq 0), or one that does not follow the record
                    # before, is read, and `verify` reports it.
                    if n == start and 0 < record.seq < first:
                        continue
                    yield record
            return
        last = min(last, head.seq)
        if first > last:
            return
        async for _, records in self._objects_from(await self._object_of(first, head), head):
            for record in records:
                if record.seq > last:
                    return
                if record.seq >= first:
                    yield record

    async def overwritten(self, first: int) -> Fault | None:
        """What the bucket shows from the object holding record `first - 1` on, from object
        1 with no head. Each object is written once, create-if-absent, so in its version
        listing a second version or a delete marker is a write over it (overwritten), and
        a number missing below a listed one or below the head an object removed outright
        (gap); objects appended since the head was read are checked alike. Then whether the
        first of them follows the one before it (`_misplaced`): a read starts there, and
        `verify` checks that each record after it follows."""
        head = await self.head()
        start = await self._object_of(max(first - 1, 1), head) if head else 1
        n = start - 1  # the last object listed once
        async for key, deleted in self._versions("seq/", after=_seq_key(n) if n else ""):
            digits = key.removeprefix("seq/")
            if len(digits) != 20 or not digits.isdigit() or int(digits) < start:
                continue
            listed = int(digits)
            if listed > n + 1:
                return Fault(await self._seq_after(n), "gap", _seq_key(n + 1))
            if deleted or listed == n:
                return Fault(await self._seq_after(listed - 1), "overwritten", _seq_key(listed))
            n = listed
        if n < (head.object if head else 0):
            return Fault(await self._seq_after(n), "gap", _seq_key(n + 1))
        if head is not None and (why := await self._misplaced(start)) is not None:
            return Fault(await self._seq_after(start - 1), why, _seq_key(start))
        return None

    async def _seq_after(self, n: int) -> int:
        """The seq after object `n`'s last record; 1 for object 0."""
        obj = await self._object(n) if n else None
        return obj.records[-1].seq + 1 if obj and obj.records else 1

    async def genesis(self) -> StoredRecord | None:
        obj = await self._object(1)
        return obj.records[0] if obj and obj.records else None

    async def _control(self) -> list[StoredRecord]:
        found: list[StoredRecord] = []
        for key in sorted(await self._list("control/")):
            seq_text, _, obj_text = key.removeprefix("control/").partition("-")
            if not (seq_text.isdigit() and obj_text.isdigit()):
                continue
            seq, n = int(seq_text), int(obj_text)
            obj = await self._object(n)
            found += [r for r in obj.records if r.seq == seq] if obj else []
        return found

    async def key_history(self, *, fresh: bool = False) -> KeyHistory:
        # A writer's history changes only through its own appends and repairs; a reader
        # reads it again after HISTORY_TTL_S, so it sees another process's rotation, and
        # whenever it asks `fresh`, as a reader that keeps its own copy does.
        stale = self.read_only and time.monotonic() - self._history_at > HISTORY_TTL_S
        if self._history is None or stale or fresh:
            self._history_at = time.monotonic()
            history = history_of(await self._control())
            self._kids = {audit_keys.key_hash(e.public_key): e.kid for e in history.entries}
            self._objects.clear()  # parsed before the key ids were known
            self._history = history
        return self._history

    async def coverage(self) -> list[StoredRecord]:
        return [r for r in await self._control() if r.kind == "coverage"]

    async def data_key_for_seal(self, period: str) -> bytes:
        self._writable()
        if period not in self._seal_keys:
            stored = await self._get(DATA_KEYS + period)
            if stored is None:
                await self._put(DATA_KEYS + period, new_data_key().encode(), locked=False)
                stored = await self._get(DATA_KEYS + period)
            if stored is None:
                raise JournalUnavailable("a journal data key was written and is not there")
            self._seal_keys = {period: opened_data_key(stored.decode())}
        return self._seal_keys[period]

    async def existing_data_key(self, period: str) -> bytes | None:
        stored = await self._get(DATA_KEYS + period)
        return None if stored is None else opened_data_key(stored.decode())

    async def sealed_data_keys(self) -> list[tuple[str, str, str]]:
        """(month, sealed key, version tag) of each month data key, for `loom secrets`."""
        out = []
        for key in sorted(await self._list(DATA_KEYS)):
            found = await self._get_tagged(key)
            if found is not None:
                out.append((key.removeprefix(DATA_KEYS), found[0].decode(), found[1]))
        return out

    async def data_key_periods(self) -> list[str]:
        """The months (YYYY-MM) whose data key exists."""
        return sorted(k.removeprefix(DATA_KEYS) for k in await self._list(DATA_KEYS))

    async def destroy_data_key(self, period: str) -> None:
        """Delete the month's key object and every version of it; idempotent."""
        self._writable()
        await self._drop(DATA_KEYS + period)
        self._seal_keys.pop(period, None)

    async def reseal_data_key(self, period: str, sealed: str, tag: str) -> bool:
        """Write the month's key as `sealed` (the same key sealed under another root) only
        while it is still the version read (`tag`), and remove its earlier versions, which
        hold it under the root being retired; False when it changed or went meanwhile."""
        self._writable()
        return await self._replace(DATA_KEYS + period, sealed.encode(), tag)


def object_bytes(first_seq: int, committed_max: datetime, notes: Sequence[str]) -> bytes:
    """A bucket object: its first record's seq and the latest committed_at of any record up
    to its last, a blank line, then the notes, each after a blank line."""
    header = f"first-seq {first_seq}\ncommitted-max {format_time(committed_max)}\n\n"
    return (header + "\n".join(notes)).encode()


def split_notes(text: str) -> list[str]:
    """The notes of an object's text after its header; [] when it does not split."""
    lines = text.split("\n")
    notes: list[str] = []
    i = 0
    while i < len(lines) - 1:
        body = lines[i : i + 5]
        i += 5
        if len(body) != 5 or i >= len(lines) or lines[i] != "":
            return []
        i += 1
        signatures = []
        while i < len(lines) and lines[i].startswith(audit_keys.SIG_PREFIX):
            signatures.append(lines[i])
            i += 1
        if not signatures or i >= len(lines) or lines[i] != "":
            return []
        notes.append("\n".join(body) + "\n\n" + "\n".join(signatures) + "\n")
        i += 1
    return notes


# The Postgres store's statements (schemas/pg_migrations/152_governance_journal.sql).
# The latest committed_at the journal holds, through the index governance_journal_committed.
_PG_COMMITTED: Final = "(SELECT max(committed_at) FROM loom.governance_journal)"
# The journal's last record, through its primary key. The chain ends there, never where the
# head row says: the server's role may update that row, and another role owns the journal.
PG_HEAD: Final = (
    f"SELECT seq, record_hash, appended_at, {_PG_COMMITTED} AS committed_at "
    "FROM loom.governance_journal ORDER BY seq DESC LIMIT 1"
)
# The lock an append takes; its statements after it read what the previous holder committed.
PG_HEAD_LOCK: Final = (
    "SELECT seq AS row_seq, record_hash AS row_hash FROM loom.governance_journal_head "
    "WHERE id = 1 FOR UPDATE"
)
# The head row beside the journal's last record (PG_HEAD), one row even when either is
# absent. One statement reads one snapshot: read apart, an append committing between the
# reads would show an intact journal's head row as moved.
PG_HEAD_CHECK: Final = (
    "SELECT h.seq AS row_seq, h.record_hash AS row_hash, j.* FROM (SELECT 1) AS one "
    "LEFT JOIN loom.governance_journal_head h ON h.id = 1 "
    f"LEFT JOIN ({PG_HEAD}) j ON true"
)
# Where the head row shows its disagreement with the journal.
_HEAD_ROW: Final = "loom.governance_journal_head"
PG_HELD: Final = "SELECT record_id FROM loom.governance_journal WHERE record_id = ANY($1::uuid[])"
PG_INSERT: Final = """
INSERT INTO loom.governance_journal
    (seq, record_id, kind, committed_at, appended_at, key_id, prev_hash, record_hash, note)
SELECT * FROM unnest($1::bigint[], $2::uuid[], $3::text[], $4::timestamptz[],
                     $5::timestamptz[], $6::text[], $7::bytea[], $8::bytea[], $9::text[])
"""
PG_MOVE_HEAD: Final = (
    "UPDATE loom.governance_journal_head SET seq = $1, record_hash = $2 "
    f"WHERE id = 1 RETURNING {_PG_COMMITTED}"
)
_PG_COLUMNS: Final = "seq, record_id, key_id, prev_hash, note"
PG_READ: Final = (
    f"SELECT {_PG_COLUMNS} FROM loom.governance_journal "
    "WHERE seq >= $1 AND seq <= $2 ORDER BY seq LIMIT $3"
)
# Through the partial index governance_journal_control.
PG_CONTROL: Final = (
    f"SELECT {_PG_COLUMNS} FROM loom.governance_journal "
    "WHERE kind IN ('genesis', 'coverage', 'rotation') ORDER BY seq"
)
PG_KEY_INSERT: Final = (
    "INSERT INTO loom.governance_journal_keys (period, sealed_key) VALUES ($1, $2) "
    "ON CONFLICT (period) DO NOTHING"
)
PG_KEY_READ: Final = "SELECT sealed_key FROM loom.governance_journal_keys WHERE period = $1"
PG_KEY_PERIODS: Final = "SELECT period FROM loom.governance_journal_keys ORDER BY period"
PG_KEY_DELETE: Final = "DELETE FROM loom.governance_journal_keys WHERE period = $1"


def _pg_head(row: Mapping[str, Any] | None) -> Head | None:
    """The journal's last record as a Head; None while the journal is empty."""
    if row is None or row["seq"] is None:
        return None
    committed = row["committed_at"]
    return Head(
        seq=int(row["seq"]),
        object=int(row["seq"]),
        record_hash=bytes(row["record_hash"]),
        appended_at=as_aware_utc(row["appended_at"]),
        committed_at=None if committed is None else as_aware_utc(committed),
    )


def _head_row_moved(row: Mapping[str, Any] | None, head: Head | None) -> Fault | None:
    """Where the head row (`row_seq`, `row_hash`) disagrees with the journal's last record
    (`head`): the record after the lower of their seqs; None when both name the same
    record, or none. A missing head row names no record."""
    last = (head.seq, head.record_hash) if head else (0, ZERO_HASH)
    named = (0, b"")
    if row is not None and row["row_seq"] is not None:
        named = (int(row["row_seq"]), bytes(row["row_hash"]))
    if named == last:
        return None
    return Fault(min(named[0], last[0]) + 1, "gap", _HEAD_ROW)


def _refuse_moved(row: Mapping[str, Any] | None, head: Head | None) -> None:
    """JournalFault for a head row that disagrees with the journal's last record: an append
    would chain from it, and nothing may."""
    if _head_row_moved(row, head) is not None:
        last = head.seq if head else 0
        raise JournalFault(f"{_HEAD_ROW} does not name the journal's last record ({last})")


# The SQLSTATE of a statement refused for the role's privileges: a journal table given to
# another role without the grants the drain needs (`loom doctor` names them).
_INSUFFICIENT_PRIVILEGE: Final = "42501"


def _pg_failure(e: BaseException) -> JournalUnavailable | None:
    if isinstance(e, pg.PostgresUnavailableError | pg.PgSessionBusyError | OSError | TimeoutError):
        return JournalUnavailable(f"postgres unreachable ({_error_name(e)})")
    if getattr(e, "sqlstate", "") == _INSUFFICIENT_PRIVILEGE:
        return JournalUnavailable(
            "postgres refused the server's role a journal table (insufficient privilege)"
        )
    return None


class PostgresStore:
    """The journal in `loom.governance_journal`, under the Postgres authority."""

    kind: StoreKind = "postgres"
    shown = "postgres journal"

    def __init__(self, *, read_only: bool = False) -> None:
        self.read_only = read_only
        self._seal_keys: dict[str, bytes] = {}

    def _writable(self) -> None:
        if self.read_only:
            raise JournalReadOnly("the governance journal store is open read-only")

    async def _call[T](self, run: Callable[..., Awaitable[T]], sql: str, *args: Any) -> T:
        try:
            return await run(sql, *args)
        except Exception as e:
            if (failure := _pg_failure(e)) is not None:
                raise failure from e
            raise

    async def _checked(self) -> tuple[Mapping[str, Any] | None, Head | None]:
        """The head row and the journal's last record, read by one statement."""
        row = await self._call(pg.fetchrow, PG_HEAD_CHECK)
        return row, _pg_head(row)

    async def ping(self) -> None:
        """Reads the head row and the journal's last record, and refuses when they disagree,
        so a drainer pass and the health check fail on a head row moved off the chain."""
        _refuse_moved(*await self._checked())

    async def head(self) -> Head | None:
        return _pg_head(await self._call(pg.fetchrow, PG_HEAD))

    async def holds(self, record_ids: Collection[str]) -> set[str]:
        ids = list(dict.fromkeys(record_ids))
        if not ids:
            return set()
        rows = await self._call(pg.fetch, PG_HELD, ids)
        return {str(r["record_id"]) for r in rows}

    async def append(
        self, items: Sequence[Pending], *, kids: Sequence[str] | None = None
    ) -> Appended:
        self._writable()
        unique = first_of_each(items)
        if not unique:
            return Appended(await self.head())
        month = _now().strftime("%Y-%m")
        keys = {month: await self.data_key_for_seal(month)}
        try:
            async with pg.transaction() as conn:
                row = await conn.fetchrow(PG_HEAD_LOCK)
                # Read under the lock: the last record and a rotation another writer
                # committed before it, whose key these records sign under.
                head = _pg_head(await conn.fetchrow(PG_HEAD))
                _refuse_moved(row, head)
                history = history_of([self._record(r) for r in await conn.fetch(PG_CONTROL)])
                seq0 = head.seq if head else 0
                held = {
                    str(r["record_id"])
                    for r in await conn.fetch(PG_HELD, [p.record_id for p in unique])
                }
                todo = [p for p in unique if p.record_id not in held]
                if not todo:
                    return Appended(head)
                now = _now()
                appended_at = max(now, head.appended_at) if head else now
                period = appended_at.strftime("%Y-%m")
                if period not in keys:
                    keys[period] = await self.data_key_for_seal(period)
                prev = head.record_hash if head else ZERO_HASH
                notes = await _build_notes(
                    todo,
                    seq=seq0 + 1,
                    prev=prev,
                    appended_at=appended_at,
                    kids=kids,
                    history=history,
                    data_key=keys[period],
                )
                hashes = [hashlib.sha256(note.encode()).digest() for _, note, _ in notes]
                await conn.execute(
                    PG_INSERT,
                    list(range(seq0 + 1, seq0 + 1 + len(notes))),
                    [p.record_id for p, _, _ in notes],
                    [str(p.record["kind"]) for p, _, _ in notes],
                    [p.committed_at for p, _, _ in notes],
                    [appended_at] * len(notes),
                    [kid for _, _, kid in notes],
                    [prev, *hashes[:-1]],
                    hashes,
                    [note for _, note, _ in notes],
                )
                last = seq0 + len(notes)
                latest = await conn.fetchval(PG_MOVE_HEAD, last, hashes[-1])
        except Exception as e:
            if (failure := _pg_failure(e)) is not None:
                raise failure from e
            raise
        head = Head(last, last, hashes[-1], appended_at, as_aware_utc(latest))
        return Appended(head, tuple(todo))

    async def repair(self) -> int:
        self._writable()
        return 0

    async def overwritten(self, first: int) -> Fault | None:
        """Whether the head row disagrees with the journal's last record. Nothing else
        shows: the triggers refuse an update, a delete and a truncate of a journal row."""
        return _head_row_moved(*await self._checked())

    def _record(self, row: Mapping[str, Any]) -> StoredRecord:
        return _stored(
            str(row["note"]),
            seq=int(row["seq"]),
            record_id=str(row["record_id"]),
            key_id=str(row["key_id"]),
            prev_hash=bytes(row["prev_hash"]),
        )

    async def read(self, first: int = 1, last: int | None = None) -> AsyncIterator[StoredRecord]:
        if last is None:
            head = await self.head()
            if head is None:
                return
            last = head.seq
        at = first
        while at <= last:
            rows = await self._call(pg.fetch, PG_READ, at, last, VERIFY_PAGE)
            if not rows:
                return
            for row in rows:
                yield self._record(row)
            at = int(rows[-1]["seq"]) + 1

    async def genesis(self) -> StoredRecord | None:
        rows = await self._call(pg.fetch, PG_READ, 1, 1, 1)
        return self._record(rows[0]) if rows else None

    async def _control(self) -> list[StoredRecord]:
        return [self._record(r) for r in await self._call(pg.fetch, PG_CONTROL)]

    async def key_history(self, *, fresh: bool = False) -> KeyHistory:
        return history_of(await self._control())  # every read is fresh

    async def coverage(self) -> list[StoredRecord]:
        return [r for r in await self._control() if r.kind == "coverage"]

    async def data_key_for_seal(self, period: str) -> bytes:
        self._writable()
        if period not in self._seal_keys:
            # The first writer's key stands; every writer seals with the one read back.
            await self._call(pg.execute_in_transaction, PG_KEY_INSERT, period, new_data_key())
            stored = await self._call(pg.fetchval, PG_KEY_READ, period)
            if stored is None:
                raise JournalUnavailable("a journal data key was written and is not there")
            self._seal_keys = {period: opened_data_key(str(stored))}
        return self._seal_keys[period]

    async def existing_data_key(self, period: str) -> bytes | None:
        stored = await self._call(pg.fetchval, PG_KEY_READ, period)
        return None if stored is None else opened_data_key(str(stored))

    async def data_key_periods(self) -> list[str]:
        """The months (YYYY-MM) whose data key exists."""
        return [str(r["period"]) for r in await self._call(pg.fetch, PG_KEY_PERIODS)]

    async def destroy_data_key(self, period: str) -> None:
        """Delete the month's key row; idempotent."""
        self._writable()
        await self._call(pg.execute, PG_KEY_DELETE, period)
        self._seal_keys.pop(period, None)


def configured() -> Literal["bucket", "postgres", ""]:
    """The journal store this deployment uses (`governance_journal.store`); '' for none."""
    return journal.store() or ""


# The stores this process opened, by kind and mode.
_OPENED: dict[tuple[StoreKind, bool], JournalStore] = {}


def open_store(kind: StoreKind | None = None, *, read_only: bool = False) -> JournalStore | None:
    """The store of `kind`, or the configured one when None; None when there is none. One
    instance per kind and mode in a process, so a bucket's head is probed once."""
    chosen = kind or configured()
    if not chosen:
        return None
    key = (chosen, read_only)
    if key not in _OPENED:
        _OPENED[key] = (
            BucketStore(read_only=read_only)
            if chosen == "bucket"
            else PostgresStore(read_only=read_only)
        )
    return _OPENED[key]


async def signing_kid() -> str | None:
    """The audit key the journal signs under now: the key that co-signs the record of the
    next rotation, so its private part outlives the key's retirement until that record is
    appended (`audit_keys.ensure`). None with no journal store or no genesis; raises what
    the store's read raises."""
    st = open_store(read_only=True)
    if st is None:
        return None
    entries = (await st.key_history()).entries
    return entries[-1].kid if entries else None


def _reset_for_tests() -> None:
    _OPENED.clear()


# -- verification --------------------------------------------------------------------------


def _check_keys(
    record: StoredRecord, parsed: ParsedNote, history: KeyHistory
) -> VerifyReason | None:
    """Why the record's signatures fail under the history, or None."""
    note = record.note.decode("utf-8", "replace")
    known = {audit_keys.key_hash(e.public_key) for e in history.entries}
    kid = history.kid_for(record.seq)
    entry = history.entry(kid) if kid else None
    if entry is None:
        return "unknown_key"
    required = [entry]
    if parsed.record.get("kind") == "rotation":
        body = parsed.record.get("body")
        previous_kid = body.get("previous_kid", "") if isinstance(body, dict) else ""
        previous = history.entry(str(previous_kid))
        if previous is None:
            return "unknown_key"
        required.append(previous)
    if entry.compromised_after is not None and record.seq > entry.compromised_after:
        return "compromised_key"
    for wanted in required:
        if not audit_keys.verify_note(note, [audit_keys.vkey(wanted.public_key)]):
            return "signature" if any(h in known for h in parsed.signers) else "unknown_key"
    return None


def verify(
    records: Sequence[StoredRecord], history: KeyHistory, *, prev: StoredRecord | None
) -> Verification:
    """One page of records in seq order, chained to `prev` (the record before the page;
    None only when the page starts at record 1). Pure; it stops at the first fault: each
    record has a place, seq 1 or above (malformed, named at the seq the chain expected);
    record 1 is a genesis (no_genesis); each seq follows the one before (gap); `prev` is the
    hash of the note before (prev_hash); the note parses (malformed) and states the record
    id it is stored under (record_id_mismatch); it verifies under the key the history
    assigns its seq, a rotation also under the key it replaces (signature), a key the
    history does not hold failing unknown_key and a compromised key past its last trusted
    seq compromised_key; appended_at never decreases (appended_at_decreased). The order of
    committed_at is not checked, and no sealed value is opened."""
    if not records:
        at = prev.seq if prev else 0
        return Verification(True, at + 1, at)
    first, last = records[0].seq, records[-1].seq
    before = prev
    before_at: datetime | None = None
    if before is not None:
        try:
            before_at = parse_note(before.note.decode("utf-8", "replace")).appended_at
        except ValueError:
            before_at = None
    for record in records:
        if record.seq < 1:  # placed nowhere: a bucket object whose header names no first seq
            at = before.seq + 1 if before is not None else 1
            return Verification(False, first, last, at, record.record_id, "malformed")

        def broken(why: VerifyReason, record: StoredRecord = record) -> Verification:
            return Verification(False, first, last, record.seq, record.record_id, why)

        try:
            parsed = parse_note(record.note.decode("utf-8", "strict"))
        except (UnicodeDecodeError, ValueError):
            return broken("malformed")
        if record.seq == 1 and parsed.record.get("kind") != "genesis":
            return broken("no_genesis")
        if before is None and record.seq != 1:
            return broken("gap")
        if before is not None and record.seq != before.seq + 1:
            return broken("gap")
        expected = hashlib.sha256(before.note).digest() if before is not None else ZERO_HASH
        if parsed.prev != expected or (record.prev_hash and record.prev_hash != expected):
            return broken("prev_hash")
        if parsed.seq != record.seq:  # a note stored at another record's place
            return broken("malformed")
        if str(parsed.record.get("record_id", "")) != record.record_id:
            return broken("record_id_mismatch")
        if (why := _check_keys(record, parsed, history)) is not None:
            return broken(why)
        if before_at is not None and parsed.appended_at < before_at:
            return broken("appended_at_decreased")
        before, before_at = record, parsed.appended_at
    return Verification(True, first, last)


def verify_history(history: KeyHistory) -> Verification:
    """The key history whole: a genesis at record 1 under the key it names current, and
    each rotation signed by its outgoing and incoming keys."""
    records = history.records
    if not records or records[0].seq != 1 or records[0].kind != "genesis":
        broken = records[0] if records else None
        return Verification(
            ok=False,
            first=1,
            last=1,
            broken_seq=broken.seq if broken else 1,
            broken_record=broken.record_id if broken else "",
            reason="no_genesis",
        )
    for record in records:
        try:
            parsed = parse_note(record.note.decode("utf-8", "strict"))
        except (UnicodeDecodeError, ValueError):
            return Verification(False, 1, record.seq, record.seq, record.record_id, "malformed")
        if (why := _check_keys(record, parsed, history)) is not None:
            return Verification(False, 1, record.seq, record.seq, record.record_id, why)
    return Verification(True, 1, records[-1].seq)


async def verify_range(
    st: JournalStore,
    *,
    first: int = 1,
    last: int | None = None,
    on_page: Callable[[Sequence[StoredRecord]], None] | None = None,
    history: KeyHistory | None = None,
) -> Verification:
    """The key history whole, then whether the store shows a record of the range written
    over or removed (`overwritten`), then records first..last in pages of VERIFY_PAGE, with
    `last` None every record through the head; with first > 1 record first - 1 is read for
    its hash only, by the same read, so the range is placed from the object the store
    checked. An empty journal verifies only while the store shows no fault and holds no
    genesis: a delete marker over the bucket's first object hides every record. Stops at
    the first fault. `on_page` is given each page once it verified, so a reader keeps what
    it needs of the range without holding all of it. `history` is the store's key history
    as its caller read it, so the caller checks its own notes under the same read; the
    store's when None."""
    head = await st.head()
    if head is None:
        if (fault := await st.overwritten(first)) is not None:
            return _faulted(first, first - 1, fault)
        if await st.holds([genesis_id()]):
            return Verification(False, first, first - 1, 1, genesis_id(), "gap")
        return Verification(True, first, first - 1)
    history = history if history is not None else await st.key_history()
    checked = verify_history(history)
    if not checked.ok:
        return checked
    until = head.seq if last is None else min(last, head.seq)
    if (fault := await st.overwritten(first)) is not None:
        return _faulted(first, until, fault)
    records = aiter(st.read(max(first - 1, 1), last))
    prev = None
    if first > 1:
        prev = await anext(records, None)
        if prev is None or prev.seq != first - 1:
            return Verification(False, first, until, first - 1, "", "gap")
    page: list[StoredRecord] = []
    reached = first - 1
    async for record in records:
        page.append(record)
        if len(page) == VERIFY_PAGE:
            result = verify(page, history, prev=prev)
            if not result.ok:
                return replace(result, first=first, last=until)
            if on_page is not None:
                on_page(page)
            prev, page = page[-1], []
        reached = record.seq
    result = verify(page, history, prev=prev)
    if not result.ok:
        return replace(result, first=first, last=until)
    if on_page is not None and page:
        on_page(page)
    if reached < until:  # the store ends before its head: a record is missing
        return Verification(False, first, until, reached + 1, "", "gap")
    return Verification(True, first, until)


def _faulted(first: int, last: int, fault: Fault) -> Verification:
    return Verification(False, first, last, fault.seq, "", fault.reason, fault.shown_by)


async def _appended(st: JournalStore, seq: int) -> datetime | None:
    """When record `seq` was appended; None when it does not read."""
    record = await anext(aiter(st.read(seq, seq)), None)
    return None if record is None else record.appended_at


async def anchor_seq(st: JournalStore, replay_start: datetime) -> int:
    """The last record appended at least ANCHOR_SLACK before `replay_start`, 1 when none:
    a bisection over seq, since appended_at never decreases. Also 1 when the head names no
    record or a record the bisection reads is not there: the verification from record 1
    then names that fault, never a read failure."""
    head = await st.head()
    if head is None or head.seq < 1:
        return 1
    bound = as_aware_utc(replay_start) - ANCHOR_SLACK
    at = await _appended(st, 1)
    if at is None or at > bound:
        return 1
    lo, hi = 1, head.seq
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if (at := await _appended(st, mid)) is None:
            return 1
        if at <= bound:
            lo = mid
        else:
            hi = mid - 1
    return lo
