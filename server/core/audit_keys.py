"""The audit key: the deployment's Ed25519 key that signs audit and journal notes in the
signed-note format (a text, a blank line, then one `— <name> <base64(key hash, signature)>`
line per signer), so a note verifies with the key's public half alone.

Each key is a row of `loom.audit_keys`: its private half sealed under the sealing root
(`server.core.secrets_at_rest`, purpose `audit_key`), its public half in the clear. The
workers-lease holder makes the first key (`ensure`, from `credential_upkeep`), and `loom
secrets rotate --audit-key` makes the next (`rotate`): it signs from two keyring refresh
intervals on, so every process reads it before any note carries it. A retired key keeps
its private half for a day, so it can co-sign the note that records its rotation, and for
as long after as the governance journal still signs under it (its rotation record not yet
appended), then `ensure` blanks it; its public half stays, so every earlier note still
verifies. Every process reads the table whole, with the store's clock, and keeps both
for `jwt_keyring_refresh_seconds`, counting the store's time on from that clock by
`datetimes.elapsed_s`, which a wall-clock step does not move and which counts a suspend: a
key activates and retires on the store's clock, whatever this host's wall clock says or
does.

Under the Postgres authority the table is Postgres's (`server.core.pg_audit_keys`), copied
from ClickHouse at the upgrade's boot (`copy_step`), which then deletes the rows it copied
there."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import struct
import time
from collections.abc import AsyncIterator, Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from server.core import leases, mode_steps, pg, pg_audit_keys
from server.core.datetimes import elapsed_s
from server.core.errors import BackendUnavailableError
from server.core.secrets_at_rest import SealingUnavailable, resealed, seal, unseal
from server.settings import settings

log = logging.getLogger(__name__)

KEY_NAME: Final = "loom.audit"  # the signed-note key name
TABLE: Final = "loom.audit_keys"
LEASE: Final = "audit_key"
STEP: Final = "table_copied:audit_keys"
_PURPOSE: Final = "audit_key"
_ALGORITHM: Final = "ed25519"
_ED25519: Final = b"\x01"  # the signed-note algorithm byte of an Ed25519 key
SIG_PREFIX: Final = "\u2014 "  # an em dash and a space open each signature line
# not a setting: a retired key co-signs its rotation note for a day, then its private part
# is blanked
_RETIRED_SIGN_GRACE_S: Final = 86_400
_COPY_PAGE: Final = 100  # not a setting: one read and one transaction of a step run once
# A waited insert: a sequential read on any replica sees it.
_WAITED: Final = {"async_insert": 0, "insert_quorum": "auto", "insert_quorum_parallel": 0}
_COLUMNS: Final = (
    "kid",
    "algorithm",
    "sealed_private",
    "public_key",
    "created_at",
    "activate_at",
    "retired_at",
)
_READ_SQL: Final = (
    f"SELECT {', '.join(_COLUMNS)}, version, now64(3) AS server_now "
    f"FROM {TABLE} FINAL ORDER BY activate_at, kid"
)
# The store's clock alone, for a read of an empty table, whose rows carry none.
_CLOCK_SQL: Final = "SELECT now64(3) AS server_now"


class AuditKeyUnavailable(BackendUnavailableError):
    """503 BACKEND_UNAVAILABLE, reason audit_key_unavailable: no audit key is active, its
    private part does not open here, or its store did not answer; `message` says which
    when a caller knows."""

    def __init__(
        self,
        message: str = "the audit key is not available: none is active, or it does not open here",
    ) -> None:
        super().__init__(message, reason="audit_key_unavailable", retry_after_s=5)


class AuditKeyGone(LookupError):
    """A named kid does not exist, or its private part was blanked past its grace."""


@dataclass(frozen=True)
class AuditKey:
    kid: str
    public_key: bytes
    activate_at: datetime
    retired_at: datetime | None


@dataclass(frozen=True)
class _Row:
    key: AuditKey
    sealed_private: str
    raw: dict[str, Any]


@dataclass
class _View:
    """The table as one read gave it."""

    rows: tuple[_Row, ...] = ()
    # The store's clock at the read: `activate_at` and `retired_at` are on it.
    server_now: datetime | None = None
    read_at: float | None = None  # elapsed_s() at the read
    # Each private part opened since the read, by kid.
    opened: dict[str, Any] = field(default_factory=dict)

    def store_now(self) -> datetime:
        """The store's time: its clock at the read, which the read of an empty table takes
        alone, moved on by the time `elapsed_s` counted since, which neither a step of the
        wall clock nor a suspend of the host leaves out of step with the store.
        AuditKeyUnavailable for a view no read gave."""
        if self.server_now is None or self.read_at is None:
            raise AuditKeyUnavailable()
        return self.server_now + timedelta(seconds=elapsed_s() - self.read_at)

    def get(self, kid: str) -> _Row | None:
        return next((r for r in self.rows if r.key.kid == kid), None)

    def active(self) -> _Row | None:
        """The newest key signing now."""
        now = self.store_now()
        live = [
            r
            for r in self.rows
            if r.key.activate_at <= now and (r.key.retired_at is None or r.key.retired_at > now)
        ]
        return max(live, key=lambda r: r.key.activate_at, default=None)

    def needs_key(self) -> bool:
        """Whether no key signs now and none waits to activate. A rotation before the first
        key leaves one waiting: a key made beside it would stop signing once that one
        activates, and nothing would retire it."""
        if self.active() is not None:
            return False
        now = self.store_now()
        return not any(r.key.activate_at > now and r.key.retired_at is None for r in self.rows)

    def past_grace(self, keep: Collection[str] = ()) -> list[_Row]:
        """The retired keys whose private part outlived its grace, but those of `keep`."""
        cut = self.store_now() - timedelta(seconds=_RETIRED_SIGN_GRACE_S)
        return [
            r
            for r in self.rows
            if r.sealed_private
            and r.key.retired_at is not None
            and r.key.retired_at <= cut
            and r.key.kid not in keep
        ]


_view = _View()
_lock: asyncio.Lock | None = None


def key_hash(public_key: bytes) -> int:
    """The signed-note key hash: the first 4 bytes of SHA-256 over the key name, a newline,
    the algorithm byte and the public key, big-endian."""
    digest = hashlib.sha256(KEY_NAME.encode() + b"\n" + _ED25519 + public_key).digest()
    return int.from_bytes(digest[:4], "big")


def vkey(public_key: bytes) -> str:
    """The signed-note verifier key: name, key hash and the encoded public key."""
    encoded = base64.b64encode(_ED25519 + public_key).decode()
    return f"{KEY_NAME}+{key_hash(public_key):08x}+{encoded}"


def _kid(public_key: bytes) -> str:
    return "ak-" + hashlib.sha256(public_key).hexdigest()[:16]


def _row(raw: dict[str, Any]) -> _Row:
    key = AuditKey(
        str(raw["kid"]),
        base64.b64decode(str(raw["public_key"])),
        raw["activate_at"],
        raw.get("retired_at"),
    )
    return _Row(key, str(raw["sealed_private"] or ""), raw)


async def _step_ready() -> None:
    """Under the Postgres authority, AuditKeyUnavailable until the upgrade's copy passed."""
    try:
        await mode_steps.ready(STEP)
    except mode_steps.StepOpen:
        raise AuditKeyUnavailable() from None


async def _read(ch: Any = None) -> _View:
    """The table, read with sequential consistency so a key another process wrote is in
    it, from whichever store holds it."""
    if pg.enabled():
        await _step_ready()
        return await _pg_view()
    from server.core.ch import get_client, sequential_reads

    client = ch or get_client()
    with sequential_reads():
        rows = await client.query_all(_READ_SQL)
        server_now = rows[0]["server_now"] if rows else await _ch_clock(client)
    return _view_of(rows, server_now)


async def _ch_clock(client: Any) -> Any:
    """The store's clock alone: a `SELECT` with no table answers one row."""
    return (await client.query_all(_CLOCK_SQL))[0]["server_now"]


async def _pg_view(conn: Any = None) -> _View:
    """The Postgres table, on `conn` or else a pooled connection, with its clock."""
    rows = await pg_audit_keys.rows(conn)
    return _view_of(rows, rows[0]["server_now"] if rows else await pg_audit_keys.clock(conn))


def _view_of(rows: list[dict[str, Any]], server_now: Any) -> _View:
    """The rows of a read, with the store's clock at it, which an empty table's read takes
    alone; AuditKeyUnavailable when the store answered no time."""
    if not isinstance(server_now, datetime):
        raise AuditKeyUnavailable()
    return _View(tuple(_row(r) for r in rows), server_now.replace(tzinfo=None), elapsed_s())


async def _current() -> _View:
    """This process's view of the table, read again once older than the keyring's refresh
    interval."""
    global _view, _lock
    if _fresh(_view):
        return _view
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        if not _fresh(_view):
            try:
                _view = await _read()
            except AuditKeyUnavailable:
                raise
            except Exception as e:  # noqa: BLE001 — an unread store is an unavailable key, never a crash
                log.warning("audit key read failed: %s", type(e).__name__)
                raise AuditKeyUnavailable() from None
    return _view


def _fresh(view: _View) -> bool:
    period = max(1.0, float(settings.jwt_keyring_refresh_seconds))
    return view.read_at is not None and elapsed_s() - view.read_at < period


def _forget() -> None:
    """The next read loads the table again: this process just changed it."""
    global _view
    _view = _View()


def _private(view: _View, row: _Row) -> Any:
    """The row's private key, opened once per read; AuditKeyUnavailable when it does not
    open under this process's roots."""
    from cryptography.hazmat.primitives import serialization

    if row.key.kid not in view.opened:
        try:
            pem = unseal(_PURPOSE, row.sealed_private, warn=False)
        except SealingUnavailable:
            pem = ""
        if not pem:
            raise AuditKeyUnavailable()
        view.opened[row.key.kid] = serialization.load_pem_private_key(pem.encode(), None)
    return view.opened[row.key.kid]


async def active() -> AuditKey:
    """The key signing now; AuditKeyUnavailable when none is active."""
    row = (await _current()).active()
    if row is None:
        raise AuditKeyUnavailable()
    return row.key


async def ready() -> bool:
    """A key is active and its private part opens here. Never raises."""
    try:
        view = await _current()
        row = view.active()
        return row is not None and _private(view, row) is not None
    except Exception:  # noqa: BLE001 — a readiness answer, never a failure
        return False


async def sign_note(body: str, *, kids: Sequence[str] | None = None) -> str:
    """`body` as a signed note: the body, a blank line, then a signature line by the active
    key, or one per kid of `kids` in that order. ValueError for a body that does not end in
    a newline or an empty `kids`; AuditKeyGone for a kid that does not exist or whose
    private part was blanked; AuditKeyUnavailable when the key does not open."""
    if not body.endswith("\n"):
        raise ValueError("a signed note's body ends in a newline")
    if kids is not None and not kids:
        raise ValueError("kids names no key")
    view = await _current()
    if kids is not None and any(view.get(k) is None for k in kids):
        _forget()  # a key another process made since this one read
        view = await _current()
    if kids is None:
        active_row = view.active()
        if active_row is None:
            raise AuditKeyUnavailable()
        signers = [active_row]
    else:
        signers = [_signer(view, kid) for kid in kids]
    data = body.encode()
    lines = [
        f"{SIG_PREFIX}{KEY_NAME} "
        + base64.b64encode(
            struct.pack(">I", key_hash(r.key.public_key)) + _private(view, r).sign(data)
        ).decode()
        + "\n"
        for r in signers
    ]
    return body + "\n" + "".join(lines)


def _signer(view: _View, kid: str) -> _Row:
    row = view.get(kid)
    if row is None or not row.sealed_private:
        raise AuditKeyGone(kid)
    return row


def _verifiers(vkeys: Sequence[str]) -> dict[tuple[str, int], Any]:
    """Each well-formed Ed25519 verifier key by (name, key hash); others are left out."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    out: dict[tuple[str, int], Any] = {}
    for text in vkeys:
        name, _, rest = text.partition("+")
        hash_hex, _, encoded = rest.partition("+")
        try:
            raw = base64.b64decode(encoded, validate=True)
            stated = int(hash_hex, 16)
        except ValueError:
            continue
        if len(hash_hex) != 8 or raw[:1] != _ED25519 or len(raw) != 33:
            continue
        public = raw[1:]
        if name != KEY_NAME or stated != key_hash(public):
            continue
        out[(name, stated)] = Ed25519PublicKey.from_public_bytes(public)
    return out


def verify_note(note: str, vkeys: Sequence[str]) -> bool:
    """Whether `note` is signed by one of `vkeys`: True only when at least one signature
    line is by one of them and every line by one of them verifies. False for an unsigned
    note, a note signed only by other keys, a malformed signature block, or any bad line by
    a given key. Lines by other keys are skipped, as the signed-note format allows."""
    from cryptography.exceptions import InvalidSignature

    split = note.rfind("\n\n")
    if split < 0:
        return False
    text, block = note[: split + 1], note[split + 2 :]
    if not block.endswith("\n"):
        return False
    keys = _verifiers(vkeys)
    checked = 0
    for line in block[:-1].split("\n"):
        if not line.startswith(SIG_PREFIX):
            return False
        name, _, encoded = line[len(SIG_PREFIX) :].partition(" ")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError:
            return False
        if len(raw) < 5:
            return False
        key = keys.get((name, int.from_bytes(raw[:4], "big")))
        if key is None:
            continue
        try:
            key.verify(raw[4:], text.encode())
        except InvalidSignature:
            return False
        checked += 1
    return checked > 0


async def keys() -> list[AuditKey]:
    """Every key, retired ones included, oldest first."""
    return [r.key for r in (await _current()).rows]


async def public_keys() -> list[tuple[str, str]]:
    """(kid, vkey) for every key, retired ones included, oldest first."""
    return [(r.key.kid, vkey(r.key.public_key)) for r in (await _current()).rows]


def _new_row(now: datetime, activate_at: datetime) -> dict[str, Any]:
    """A fresh key's row, its private part sealed under the sealing root. It names its
    version, as `_changed` rows do, so a rotation inserts it beside them in one statement."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return {
        "kid": _kid(public),
        "algorithm": _ALGORITHM,
        "sealed_private": seal(_PURPOSE, pem),
        "public_key": base64.b64encode(public).decode(),
        "created_at": now,
        "activate_at": activate_at,
        "retired_at": None,
        "version": time.time_ns(),
    }


def _changed(row: _Row, **changes: Any) -> dict[str, Any]:
    """A new version of `row` with `changes`, above the version read whatever this host's
    clock, so it replaces the row."""
    stored = {k: row.raw[k] for k in _COLUMNS}
    return stored | changes | {"version": max(int(row.raw["version"]) + 1, time.time_ns())}


@contextlib.asynccontextmanager
async def _held(ch: Any, wait_s: float) -> AsyncIterator[None]:
    """The audit key's cluster lease, each statement bounded within it."""
    from server.core.ch import statement_timeout

    async with leases.cluster_lease(LEASE, ttl_s=60, wait_s=wait_s, ch=ch):
        with statement_timeout(leases.statement_bound(60)):
            yield


async def ensure(*, keep: Collection[str] | None) -> str | None:
    """Make the first key when none is active or waits to activate, and blank the private
    part of every key past its grace but those of `keep`, the keys a signer still needs (the
    governance journal's current key), or of none when `keep` is None (a caller that could
    not tell which); the kid made, or None. `keep` has no default, so every caller says what
    it keeps. One process at a time: None while another holds the lease."""
    if pg.enabled():
        made = await _pg_ensure(keep)
    else:
        from server.core.ch import get_client

        ch = get_client()
        try:
            async with _held(ch, wait_s=0):
                made = await _ch_ensure(ch, keep)
        except leases.LeaseBusy:
            return None
    _forget()
    return made


async def _ch_ensure(ch: Any, keep: Collection[str] | None) -> str | None:
    view = await _read(ch)
    made = None
    if view.needs_key():
        now = view.store_now()
        row = _new_row(now, now)
        await ch.insert(TABLE, [row], settings=_WAITED)
        made = str(row["kid"])
    past = [] if keep is None else view.past_grace(keep)
    blank = [_changed(r, sealed_private="") for r in past]
    if blank:
        await ch.insert(TABLE, blank, settings=_WAITED)
        await _drop_older(ch, blank)
    return made


async def _drop_older(ch: Any, rows: Sequence[dict[str, Any]]) -> None:
    """Delete each kid's versions below the one just written, which still hold its private
    part under an earlier root or before its blanking. A few rows: a lightweight delete."""
    for row in rows:
        await ch.execute(
            f"DELETE FROM {TABLE} WHERE kid = {{kid:String}} AND version < {{version:UInt64}}",
            {"kid": row["kid"], "version": row["version"]},
        )


async def _pg_ensure(keep: Collection[str] | None) -> str | None:
    await _step_ready()
    async with pg.transaction() as conn:
        if not await pg_audit_keys.lock(conn):
            return None
        view = await _pg_view(conn)
        made = None
        if view.needs_key():
            now = view.store_now()
            row = _new_row(now, now)
            await pg_audit_keys.insert(row, conn)
            made = str(row["kid"])
        if keep is not None:
            await pg_audit_keys.blank([r.key.kid for r in view.past_grace(keep)], conn)
    return made


async def rotate() -> str:
    """Make a new key that signs from two keyring refresh intervals on, and retire every
    earlier key then, each keeping its private part for the grace; the new kid."""
    period = 2 * max(1.0, float(settings.jwt_keyring_refresh_seconds))
    if pg.enabled():
        await _step_ready()
        now = await pg_audit_keys.clock()
        row = _new_row(now, now + timedelta(seconds=period))
        await pg_audit_keys.rotate(row)
    else:
        from server.core.ch import get_client

        ch = get_client()
        async with _held(ch, wait_s=30):
            view = await _read(ch)
            now = view.store_now()
            row = _new_row(now, now + timedelta(seconds=period))
            retired = [
                _changed(r, retired_at=row["activate_at"])
                for r in view.rows
                if r.key.retired_at is None
            ]
            await ch.insert(TABLE, [row, *retired], settings=_WAITED)
    _forget()
    return str(row["kid"])


async def reseal(*, dry_run: bool, ch: Any) -> tuple[int, list[str]]:
    """`loom secrets reseal` under ClickHouse-only: each key whose private part opens under
    a root other than the sealing root, sealed again (unless `dry_run`), then its
    earlier versions deleted, so no copy stays under the earlier root. Only a run that
    writes takes the audit key's lease, and it reads the keys again under it; a dry run, or
    one with no key to move, is one read. How many, and the kids no root opens."""
    out, unopened = _resealed(await _read(ch))
    if out and not dry_run:
        async with _held(ch, wait_s=120):
            out, unopened = _resealed(await _read(ch))
            if out:
                await ch.insert(TABLE, out, settings=_WAITED)
                await _drop_older(ch, out)
        _forget()
    return len(out), unopened


def _resealed(view: _View) -> tuple[list[dict[str, Any]], list[str]]:
    """The next version of each key whose private part another root opens, sealed under the
    sealing root, and the kids no root opens."""
    out: list[dict[str, Any]] = []
    unopened: list[str] = []
    for r in view.rows:
        if not r.sealed_private:
            continue
        if not unseal(_PURPOSE, r.sealed_private, warn=False):
            unopened.append(r.key.kid)
        if (new := resealed(_PURPOSE, r.sealed_private)) is not None:
            out.append(_changed(r, sealed_private=new))
    return out, unopened


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------


def copy_step(ch: Any) -> mode_steps.Step:
    """The one-time step that copies every key from ClickHouse into Postgres, a page of
    kids at a time from the last kid copied, then deletes the copied rows from ClickHouse.
    No erasure reaches an audit key, which holds no tenant data, so it leaves no saga's
    scope out."""

    async def page(after: str | None) -> mode_steps.Page:
        rows = await ch.query_all(
            f"SELECT {', '.join(_COLUMNS)} FROM {TABLE} FINAL "
            "WHERE kid > {after:String} ORDER BY kid LIMIT {limit:UInt32}",
            params={"after": after or "", "limit": _COPY_PAGE},
        )
        if not rows:
            return mode_steps.Page(None, None)
        last = rows[-1]["kid"] if len(rows) == _COPY_PAGE else None
        return mode_steps.Page(lambda conn: pg_audit_keys.copy_rows(conn, rows), last)

    async def clear() -> None:
        # Every row Postgres holds, so no private part stays where a reseal no longer
        # reaches. A few rows: a lightweight delete, which the statement waits for.
        kids = await pg_audit_keys.kids()
        if kids:
            await ch.execute(
                f"DELETE FROM {TABLE} WHERE kid IN {{kids:Array(String)}}", {"kids": kids}
            )

    return mode_steps.Step(page, clear=clear)


def _reset_for_tests() -> None:
    global _lock
    _forget()
    _lock = None
