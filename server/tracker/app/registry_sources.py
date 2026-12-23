"""Self-service tracker sources: `loom.qa_sources` as the second
input of the tracker source map, beside the operator's `LOOM_TRACKER_SOURCES_JSON`.

A row is the same entry the operator would have written — endpoint,
database, read-only credential, the namespaces reading it — added by a
signed-in person of the org through `tracker.source.add`. This module refreshes
the in-process snapshot (`refresh_db_sources`, TTL
`tracker_sources_refresh_seconds`, forced after a write), the way the code plane's
`repo_registry` does for `loom.code_repos`; `server/tracker/domain/sources.py`
holds it (`registered`) and merges it with the operator's JSON: an operator source wins over
a registered source of the same name in the same org.

The password is stored sealed at rest (`server.core.secrets_at_rest`, the code
plane's shape) and never leaves this process except toward the source itself.
Only an add and a rotation seal a new one: every other version row carries the
stored ciphertext, sealed again only when a root other than the sealing root
opens it. A retired row keeps no password.

A row is written whole, so the op that writes one holds the source's claim
(`server.auth.grant_claims.source_change`) from its read of the row as stored
(`read_registry`) to the write, and each version is past the newest one stored for the
name (`next_version`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import weakref
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from server.core import readiness
from server.core.datetimes import naive_utc_now_seconds as _now
from server.core.secrets_at_rest import SealingUnavailable, resealed, seal, unseal
from server.core.slots import loop_value
from server.core.versions import next_version
from server.observability import degradations
from server.settings import settings
from server.tracker.domain import sources
from server.tracker.domain.scope import Audience
from server.tracker.domain.sources import DbSource
from server.tracker.store.source import qa_intel

logger = logging.getLogger("loom.tracker.registry_sources")

TABLE = "loom.qa_sources"


# --- the password at rest ------------------------------------------------------


_PASSWORD_PURPOSE = "qa_sources.password"


def encrypt_password(plain: str) -> str:
    return seal(_PASSWORD_PURPOSE, plain)


def decrypt_password(enc: str) -> str:
    return unseal(_PASSWORD_PURPOSE, enc)


# --- snapshot ------------------------------------------------------------------

_LOADED_AT = 0.0


def _namespaces_of(raw: Any, *, org: str, name: str) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception as e:  # noqa: BLE001 — an unparseable stored map links no namespace
        # The kind only: the stored text names the source's namespaces.
        logger.warning(
            "tracker source %s/%s: stored namespace map did not parse (%s); it links no namespace",
            org,
            name,
            type(e).__name__,
        )
        return {}
    out: dict[str, dict[str, Any]] = {}
    for ns, spec in (data or {}).items():
        if not isinstance(spec, dict) or not str(ns).strip():
            continue
        out[str(ns)] = {
            "repos": [str(r) for r in (spec.get("repos") or []) if str(r).strip()],
            "restricted": bool(spec.get("restricted", False)),
            "join_policy": str(spec.get("join_policy") or ""),
            **_stored_audience(spec.get("audience"), org=org, name=name, ns=str(ns)),
        }
    return out


def _stored_audience(raw: Any, *, org: str, name: str, ns: str) -> dict[str, Any]:
    """`{"audience": ...}` for a stored audience that validates, else `{}`: a restricted
    namespace without one serves nothing. A dropped one is warned once per process, by its
    type, never its values: every sources refresh parses it again."""
    if raw is None:
        return {}
    try:
        return {"audience": Audience.model_validate(raw).model_dump()}
    except ValidationError:
        sources._warn_once(
            f"stored-audience:{org}/{name}/{ns}",
            f"tracker source {org}/{name}: namespace {ns}: stored audience "
            f"({type(raw).__name__}) is not valid; the namespace serves nothing",
        )
        return {}


_COLUMNS = (
    "org, name, host, port, secure, database, user, password_enc, namespaces_json, created_by, "
    "mapping_json, created_at"
)


async def _read_rows(client: Any) -> list[dict[str, Any]]:
    """The active rows."""
    rows: list[dict[str, Any]] = await client.query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE active ORDER BY org, name"
    )
    return rows


def row_to_source(r: dict[str, Any]) -> DbSource:
    """The snapshot entry of a row. A password under the sealing root while the key manager
    has not unwrapped it loads unopened: the snapshot is read again once it does
    (`server.boot.reopen_sealed_snapshots`)."""
    sealed = str(r.get("password_enc") or "")
    waits = False
    try:
        # Warned of once, at the read (`_warn_of_unopened`).
        password = unseal(_PASSWORD_PURPOSE, sealed, warn=False)
    except SealingUnavailable:
        password, waits = "", True
    return DbSource(
        org=str(r.get("org") or ""),
        name=str(r.get("name") or ""),
        host=str(r.get("host") or ""),
        port=int(r.get("port") or 8443),
        secure=bool(r.get("secure", True)),
        database=str(r.get("database") or ""),
        user=str(r.get("user") or ""),
        password=password,
        namespaces=_namespaces_of(
            r.get("namespaces_json"), org=str(r.get("org") or ""), name=str(r.get("name") or "")
        ),
        created_by=str(r.get("created_by") or ""),
        mapping_json=str(r.get("mapping_json") or ""),
        created_at=r.get("created_at") if isinstance(r.get("created_at"), datetime) else None,
        password_enc=sealed,
        password_waits=waits,
    )


# The registered sources whose stored password did not open at this process's last read.
_UNOPENED: frozenset[tuple[str, str]] = frozenset()


def _warn_of_unopened(read: list[DbSource]) -> None:
    """One warning for each source whose stored password stopped opening since the last
    read: a listing or a check of such a source reads the registry at every call."""
    global _UNOPENED
    unopened = frozenset((s.org, s.name) for s in read if s.password_unopened)
    for org, name in sorted(unopened - _UNOPENED):
        logger.warning(
            "tracker source %s/%s: its stored password no longer decrypts (secret rotated?)",
            org,
            name,
        )
    _UNOPENED = unopened


async def refresh_db_sources(*, force: bool = False, ch: Any | None = None) -> list[DbSource]:
    """Re-read `loom.qa_sources` when the snapshot is older than
    `tracker_sources_refresh_seconds` (or `force`). Never raises: a directory that
    cannot be read keeps the last snapshot."""
    if not bool(settings.tracker_self_service_enabled):
        return []
    if force or not _fresh():
        await _read(force=force, ch=ch)
    return sources.registered()


def _fresh() -> bool:
    """The snapshot was read less than `tracker_sources_refresh_seconds` ago."""
    ttl = float(settings.tracker_sources_refresh_seconds)
    return bool(_LOADED_AT) and time.monotonic() - _LOADED_AT < ttl


async def read_registry() -> bool:
    """A forced read of the registry that says whether it landed, for a change that
    decides from the rows as stored: False when the read failed and the snapshot is the
    last one read, which can miss a write another process made. Its caller has required
    self-service (`tracker_self_service_enabled`), which is not read here."""
    return await _read(force=True, ch=None)


# One registry read at a time, so a read's rows are installed only after those of the
# read that started before it. A lock binds to one event loop: each loop has its own.
_READS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
# The statements begun, and the number among them of the last forced read that landed.
_BEGUN = 0
_FORCED_LANDED = 0


@contextlib.asynccontextmanager
async def _turn() -> AsyncIterator[bool]:
    """This read's turn at the registry: whether it waited for one. The wait and the
    statement share the deadline a read statement has here (`class_timeout_s`), so a
    read costs its caller no longer than its statement alone would: a read that waited
    runs its statement in what is left, and one whose wait took it all raises."""
    from server.core.ch import class_timeout_s, statement_timeout

    one_read = loop_value(_READS, asyncio.Lock)
    waited, limit, asked = one_read.locked(), class_timeout_s("read"), time.monotonic()
    if limit <= 0:
        async with one_read:
            yield waited
        return
    try:
        async with asyncio.timeout(limit):
            await one_read.acquire()
    except TimeoutError:
        raise TimeoutError(f"the reads before this one took its {limit:g} s") from None
    try:
        left = limit - (time.monotonic() - asked)
        if left <= 0:
            raise TimeoutError(f"the reads before this one took its {limit:g} s")
        with statement_timeout(left):
            yield waited
    finally:
        one_read.release()


async def _read(*, force: bool, ch: Any | None) -> bool:
    """Read the active rows into the snapshot, after every read that started before this
    one: a plain read still in flight when a forced one starts cannot put its older rows
    back over the forced one's.

    A read that waited runs no statement when the wait left the snapshot it wanted. A
    plain read wants any read's: one that landed while it waited. A forced read follows
    a write, so it wants the rows of a forced read whose statement began after it asked.
    However many reads ask while one is in flight, two statements serve them.

    False when the read failed, or when a plain read waited and no read landed: noted,
    and the last snapshot is kept."""
    global _LOADED_AT, _BEGUN, _FORCED_LANDED
    try:
        from server.core.ch import get_client, sequential_reads, shared_work

        client = ch or get_client()
        loaded_at, begun = _LOADED_AT, _BEGUN
        async with _turn() as waited:
            if force and _FORCED_LANDED > begun:
                return True
            if waited and not force:
                if _LOADED_AT != loaded_at:
                    return True
                # The read waited for failed or was cut: this answer is the last
                # snapshot's too, and the next request reads.
                degradations.partial(
                    "tracker", "sources_registry_unread", "the read in flight did not land"
                )
                return False
            _BEGUN += 1
            number, now = _BEGUN, time.monotonic()
            # A forced refresh follows a write (add, rotate, retire)
            # or a miss right after one on another process; on Cloud a plain read
            # can land on a replica that has not seen that write yet. Every request reads
            # the snapshot, so the read runs outside a best-effort lane.
            with shared_work(), sequential_reads() if force else contextlib.nullcontext():
                rows = await _read_rows(client)
            read = [row_to_source(r) for r in rows if r.get("name") and r.get("host")]
            _warn_of_unopened(read)
            sources.set_registered(read)
            _LOADED_AT = now
            if force:
                _FORCED_LANDED = number
            # A source that left the map: its slot and client go with it.
            qa_intel.close_removed()
    except Exception as e:  # noqa: BLE001 — keep the last snapshot
        degradations.partial("tracker", "sources_registry_unread", e)
        logger.warning(
            "tracker_sources: refresh failed, keeping %d entries: %s",
            len(sources.registered()),
            e,
        )
        return False
    return True


def loaded() -> bool:
    """One read of `loom.qa_sources` has landed in this process (or self-service
    is off, so there is nothing to load). Readiness waits for it."""
    return bool(_LOADED_AT) or not bool(settings.tracker_self_service_enabled)


def readiness_check() -> readiness.CheckResult:
    return readiness.result(loaded(), "tracker registry not loaded")


def find(org: str, name: str) -> DbSource | None:
    return next((s for s in sources.registered() if s.org == org and s.name == name), None)


def reset_for_tests(rows: list[DbSource] | None = None) -> None:
    global _LOADED_AT, _UNOPENED, _BEGUN, _FORCED_LANDED
    _UNOPENED = frozenset()
    _READS.clear()
    _BEGUN = _FORCED_LANDED = 0
    sources.set_registered(list(rows or []))
    _LOADED_AT = time.monotonic() if rows else 0.0


# --- writes ----------------------------------------------------------------------


def _sealed_password(src: DbSource, new: str | None, *, active: bool) -> str:
    """The sealed password a version row of `src` holds. A retired row keeps none: no
    read returns it, and a sealed copy would outlive the source and be sealed again at
    every root replacement. `new`, an add's or a credential rotation's, is sealed. Every
    other row carries the stored one. One another root opens is sealed again under the
    sealing root (`resealed`): the row can be newer than the one `loom secrets reseal`
    wrote, and has to open once the previous root is removed. One the sealing root opens,
    or no root here opens (one that waits for the key manager among them), is written as it
    is, so a root that does not open it replaces nothing. While the key manager has not
    unwrapped the sealing root, a carried password and a new one alike raise
    SealingUnavailable (503), and the write stores nothing."""
    if not active:
        return ""
    if new is not None:
        return encrypt_password(new)
    if src.password and decrypt_password(src.password_enc) != src.password:
        # Built by hand, or changed since its row was read: the row would not store it.
        raise ValueError("a source whose password is not its sealed one is written with password=")
    return resealed(_PASSWORD_PURPOSE, src.password_enc) or src.password_enc


def _row(src: DbSource, *, password: str | None, active: bool, now: Any) -> dict[str, Any]:
    """A version row of `src` but for its version, which `insert_source` reads."""
    return {
        "org": src.org,
        "name": src.name,
        "host": src.host,
        "port": int(src.port),
        "secure": bool(src.secure),
        "database": src.database,
        "user": src.user,
        "password_enc": _sealed_password(src, password, active=active),
        "namespaces_json": json.dumps(src.namespaces, sort_keys=True),
        "created_by": src.created_by,
        "mapping_json": src.mapping_json,
        "active": active,
        "created_at": src.created_at or now,
        "updated_at": now,
    }


async def insert_source(
    src: DbSource, *, password: str | None = None, active: bool = True, ch: Any | None = None
) -> None:
    """Write a source (a new version row; the same (org, name) supersedes). `password` is
    a new one, sealed here; without it the row carries the sealed password `src` was read
    with (`_sealed_password`), and a `src` whose password is not the one its sealed
    password opens to is refused. The caller holds the source's claim
    (`grant_claims.source_change`) and passes the row as it read it there, or for an add
    the row it built. The version is past the newest row stored for the name, a retired
    one included, on ClickHouse's clock: under FINAL the highest version is the row,
    whatever host wrote it. It is past the version after that row too, which `loom
    secrets reseal` writes its copy of the row at without the claim, so a change stays
    the newer row whenever the copy lands."""
    from server.core.ch import get_client

    client = ch or get_client()
    # Built first: a password the row would not store is refused before any statement.
    row = _row(src, password=password, active=active, now=_now())
    row["version"] = 1 + await next_version(client, TABLE, {"org": src.org, "name": src.name})
    await client.insert(TABLE, [row])


async def deactivate_source(src: DbSource, *, ch: Any | None = None) -> None:
    """Retire `src`, the row its caller read under the source's claim: a new version with
    active=false and no password, every other column carried forward
    (ReplacingMergeTree)."""
    await insert_source(src, active=False, ch=ch)


async def active_count(org: str, *, ch: Any | None = None) -> int:
    from server.core.ch import get_client

    client = ch or get_client()
    row = await client.query_one(
        f"SELECT count() AS n FROM {TABLE} FINAL WHERE org = {{org:String}} AND active",
        params={"org": org},
    )
    return int((row or {}).get("n") or 0)


__all__ = [
    "TABLE",
    "active_count",
    "deactivate_source",
    "decrypt_password",
    "encrypt_password",
    "find",
    "insert_source",
    "read_registry",
    "refresh_db_sources",
    "reset_for_tests",
    "row_to_source",
]
