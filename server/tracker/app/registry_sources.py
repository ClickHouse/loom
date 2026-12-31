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

import contextlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from pydantic import ValidationError

from server.core import readiness
from server.core.datetimes import naive_utc_now_seconds as _now
from server.core.secrets_at_rest import SealingUnavailable, resealed, seal, unseal
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import MISS, TtlCache
from server.core.versions import next_version
from server.observability import degradations
from server.settings import settings
from server.tracker.domain import sources, store_loom
from server.tracker.domain.errors import TrackerUnavailable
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
            **_database_spelling(spec.get(sources.DATABASE_SPELLING)),
        }
    return out


def _database_spelling(raw: Any) -> dict[str, Any]:
    """`{DATABASE_SPELLING: ...}` for the spelling a binding switched to Loom's store keeps
    for its external database, else `{}`."""
    if not isinstance(raw, dict):
        return {}
    return {
        sources.DATABASE_SPELLING: {
            part: [str(c) for c in (raw.get(part) or []) if str(c).strip()]
            for part in ("repos", "containers")
        }
    }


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
    "mapping_json, created_at, store, store_spec"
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
        store=str(r.get("store") or "external"),
        store_spec_json=str(r.get("store_spec") or ""),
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
    ttl = float(settings.tracker_sources_refresh_seconds)
    if not force and _LOADED_AT and time.monotonic() - _LOADED_AT < ttl:
        return sources.registered()
    await _read(force=force, ch=ch)
    return sources.registered()


async def read_registry() -> bool:
    """A forced read of the registry, for a change that decides from the rows as stored.
    True when the snapshot holds its rows or those of a later forced read; False when the
    read failed, or when a plain read's rows replaced a later forced read's: the snapshot
    can then miss a write another process made. Its caller has required self-service
    (`tracker_self_service_enabled`), which is not read here."""
    return await _read(force=True, ch=None)


# The statements begun, whether the snapshot holds a forced read's rows, and the number,
# among the statements, of the newest forced read that landed.
_BEGUN = 0
_HELD_FORCED = False
_FORCED_NEWEST = 0


class Overtaken(Exception):
    """A forced read that answers after a later one, whose rows a plain read has
    replaced, cannot say the snapshot holds the write it followed."""


def _newer_rows_landed(number: int, forced_newest: int, *, force: bool) -> bool:
    """Whether a forced read landed whose rows are newer than those statement `number`
    read, which began when `forced_newest` was the newest forced read landed. Statements
    run side by side, so one can answer after a later one has. A forced read follows a
    write and reads with sequential consistency:

    - a plain read's rows are treated as the older ones once a forced read landed after
      it began, whichever statement began first: a plain statement can be answered by a
      replica that has not seen that write. A change another process stored between the
      two statements then waits for the next refresh;
    - a forced read's rows are older than those of a forced read that began after it."""
    if force:
        return _FORCED_NEWEST > number
    return _FORCED_NEWEST != forced_newest


async def _read(*, force: bool, ch: Any | None) -> bool:
    """Read the active rows into the snapshot, unless a forced read with newer ones
    landed by the time they are read (`_newer_rows_landed`): the snapshot is then left as
    it is. False when the read failed, or when a forced read finds a plain read's rows
    over the newer ones, which may lack the write it followed: noted, with the last
    snapshot kept."""
    global _LOADED_AT, _BEGUN, _HELD_FORCED, _FORCED_NEWEST
    now = time.monotonic()
    try:
        from server.core.ch import get_client, sequential_reads, shared_work, uncounted_in_request

        client = ch or get_client()
        _BEGUN += 1
        number, forced_newest = _BEGUN, _FORCED_NEWEST
        # A forced refresh follows a write (add, rotate, retire)
        # or a miss right after one on another process; on Cloud a plain read
        # can land on a replica that has not seen that write yet. Every request reads
        # the snapshot, so the read runs outside a best-effort lane, and it reads every
        # org's sources, so it is the request's private work.
        with (
            shared_work(),
            uncounted_in_request(),
            sequential_reads() if force else contextlib.nullcontext(),
        ):
            rows = await _read_rows(client)
        if _newer_rows_landed(number, forced_newest, force=force):
            if force and not _HELD_FORCED:
                # A plain read replaced the newer rows, and its statement can lag.
                raise Overtaken("a later forced read landed first, then a plain read")
            return True
        # A binding on Loom's store has no host
        read = [
            row_to_source(r)
            for r in rows
            if r.get("name") and (r.get("host") or r.get("store") == "loom")
        ]
        _warn_of_unopened(read)
        sources.set_registered(read)
        _LOADED_AT, _HELD_FORCED = now, force
        if force:
            _FORCED_NEWEST = number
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


def by_name() -> dict[tuple[str, str], DbSource]:
    """The snapshot's rows by (org, name), for a caller that looks up many: the row `find`
    finds for each, the first of its key."""
    return {(s.org, s.name): s for s in reversed(sources.registered())}


# --- the store a binding reads now ------------------------------------------------


@dataclass(frozen=True)
class ActiveStore:
    """A binding's store as its registry row holds it now."""

    store: str
    store_spec_json: str
    active: bool


# not a setting: how long after a store switch on another replica this process may still
# serve the store the binding left
_ACTIVE_TTL_S = 1.0
# Keyed (org, name), the name the org knows the binding by, as the row is; never the key of
# its endpoint. A missing row is kept too, as None.
_ACTIVE: TtlCache[tuple[str, str], ActiveStore | None] = TtlCache(
    _ACTIVE_TTL_S, name="tracker.active_store", maxsize=4096
)
# One read of a binding's row at a time: the requests that miss while it runs share it. The
# cache's generation is in the key, so a request after `forget_active` never joins a read
# that began before the write.
_ACTIVE_READS: SingleFlight[tuple[str, str, int], ActiveStore | None] = SingleFlight()


async def active_store(org: str, name: str) -> ActiveStore | None:
    """The store of the binding `org` knows as `name`, read by its key: at most a second
    old in this process, so a switch made on any replica is served here within that
    second. None when no row holds the name. A failed read raises and is not kept: the
    caller refuses rather than read the store the snapshot names."""
    hit = _ACTIVE.get((org, name), MISS)
    if hit is not MISS:
        return cast(ActiveStore | None, hit)
    return await _read_past_kept(org, name)


async def _read_past_kept(org: str, name: str) -> ActiveStore | None:
    """The binding's row read now, whatever store is kept for it, then kept in its place. A
    read already running for it is shared: it began after the kept store was put."""
    generation = _ACTIVE.generation
    return await _ACTIVE_READS.run(
        (org, name, generation), lambda: _read_active(org, name, generation)
    )


async def _read_active(org: str, name: str, generation: int) -> ActiveStore | None:
    """The binding's row read by its key, kept for a second from when the read began, unless
    `forget_active` ran since `generation` was taken."""
    from server.core.ch import decision_reads, get_client, sequential_reads, shared_work

    started = time.monotonic()
    # A fill every request of the binding reads: outside any one request's best-effort
    # lane, so a refusal there is never kept as everyone's answer. Its answer decides
    # whether a retired binding still serves and which store answers.
    with shared_work(), sequential_reads(), decision_reads():
        row = await get_client().query_one(
            f"SELECT store, store_spec, active FROM {TABLE} FINAL"
            " WHERE org = {org:String} AND name = {name:String} LIMIT 1",
            {"org": org, "name": name},
        )
    got = (
        ActiveStore(
            str(row["store"] or "external"), str(row["store_spec"] or ""), bool(row["active"])
        )
        if row
        else None
    )
    # A `forget_active` while the read ran voids it: the read may predate the write.
    _ACTIVE.put((org, name), got, started=started, generation=generation)
    return got


def forget_active(org: str, name: str) -> None:
    """Drop the kept store of the binding `org` knows as `name`, after a write of its row:
    the next request reads the row again."""
    _ACTIVE.pop((org, name))


_UNREAD = "the tracker binding could not be read"

# One reconcile of a binding with this process's snapshot at a time: the requests that see
# the same disagreement while it runs share its read of the row and its forced read of the
# registry. The snapshot's store and stored spec, and the cache's generation, are in the
# key, so a request after a write of a row (`forget_active`) never joins a reconcile that
# began before it.
_RECONCILES: SingleFlight[tuple[str, str, str, str, int], tuple[ActiveStore | None, bool]] = (
    SingleFlight()
)


def _store_differs(row: ActiveStore | None, store: str, spec: store_loom.StoreSpec | None) -> bool:
    """Whether the binding's live `row` names another store than `store`, or on Loom's
    store another spec than `spec`: a snapshot of the other one holds the repositories and
    audience containers as that one spells them."""
    if row is None or not row.active:
        return False
    if row.store != store:
        return True
    return store == "loom" and store_loom.parse_spec(row.store_spec_json) != spec


async def reconciled_store(
    org: str, name: str, store: str, spec: store_loom.StoreSpec | None
) -> tuple[ActiveStore | None, bool]:
    """The live row of the binding `org` knows as `name` (`active_store`), reconciled with
    this process's snapshot, which names `store` and, on Loom's store, `spec` for it, and
    whether the snapshot was read again (`_reconcile`). Raises `TrackerUnavailable` when the
    row cannot be read or the fresh snapshot still disagrees: a caller never falls back to
    the store or spec the snapshot names, which the binding may have just left."""
    try:
        row = await active_store(org, name)
        if not _store_differs(row, store, spec):
            return row, False
        key = (org, name, store, spec.stored if spec is not None else "", _ACTIVE.generation)
        row, refreshed = await _RECONCILES.run(key, lambda: _reconcile(org, name, store, spec))
    except Exception as e:  # re-raised as the refusal every reader of the binding answers
        logger.warning("tracker: the binding's store read failed: %s", type(e).__name__)
        raise TrackerUnavailable(_UNREAD) from e
    if not refreshed:
        return row, False
    # a refresh that failed keeps the last snapshot, and a second change may have landed
    # since: decided on the snapshot this request reads next
    held = find(org, name)
    if held is not None and _store_differs(
        row, held.store, store_loom.parse_spec(held.store_spec_json)
    ):
        raise TrackerUnavailable(_UNREAD)
    return row, True


async def _reconcile(
    org: str, name: str, store: str, spec: store_loom.StoreSpec | None
) -> tuple[ActiveStore | None, bool]:
    """The binding's row, and whether the registry was read again, when its kept row names
    another store or spec than the snapshot's `store` and `spec`: one of the two is stale.
    The row is read again past the kept one, and when it still disagrees the registry is
    read again (the forced read a registry write makes), since the snapshot's endpoint of
    the store the binding left has none of the other store's fields, and its namespaces
    are spelled for the spec the binding left."""
    row = await _read_past_kept(org, name)
    if not _store_differs(row, store, spec):
        return row, False
    await refresh_db_sources(force=True)
    return row, True


def reset_for_tests(rows: list[DbSource] | None = None) -> None:
    global _LOADED_AT, _UNOPENED, _BEGUN, _HELD_FORCED, _FORCED_NEWEST
    _ACTIVE.clear()
    _UNOPENED = frozenset()
    _BEGUN, _HELD_FORCED, _FORCED_NEWEST = 0, False, 0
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
        "store": src.store,
        "store_spec": src.store_spec_json,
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
    "ActiveStore",
    "active_count",
    "active_store",
    "by_name",
    "deactivate_source",
    "decrypt_password",
    "encrypt_password",
    "find",
    "forget_active",
    "insert_source",
    "read_registry",
    "reconciled_store",
    "refresh_db_sources",
    "reset_for_tests",
    "row_to_source",
]
