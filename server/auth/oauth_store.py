"""Where OAuth state lives.

What a sign-in spends or moves once is kept in Keeper (claims.py), changed only
by compare-and-set: a code, a device grant, a single-use mark per identity
provider callback the provider vouched for (`callback:<state>`), an MCP
approval awaiting its click (`pending`), and which refresh token is each
session's current one (`family:<id>`). Of two requests spending the same
credential exactly one wins. The rest is in `loom.oauth_state` (ClickHouse):
registered clients, refresh tokens' grants (written before the token is handed
out, read with sequential consistency) and owed revocations.

Codes, refresh tokens and device codes are bearer secrets, so they are keyed by
`token_id(token)` (sha256 hex), never the token: a key or row read out of
storage is not a working credential. Device user codes are keyed with the
server secret by device.py; the identity provider's refresh token has to be
sent back to it, so it is sealed (secrets_at_rest). Expiry is a Unix epoch.

A record read from Keeper carries `held`, the values this request read or
wrote by key, so its next write swaps from them: a put-back after a failure,
or the next step of a device grant.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from typing import Any, Literal, NotRequired, Protocol, TypedDict, cast

from server.auth import claims
from server.core.secrets_at_rest import seal, unseal

_T = "loom.oauth_state"
UPSTREAM_PURPOSE = "oidc refresh token"
PENDING_TTL = 600  # an IdP sign-in's cookie, and an MCP approval: time to finish either

DeviceStatus = Literal["pending", "approved", "denied"]


class Grant(TypedDict):
    """A code or refresh token: who it signs in, for which client, in which
    session `family`. A refresh token has no redirect_uri or code_challenge."""

    client_id: str
    redirect_uri: str
    code_challenge: str
    subject: str
    org: str
    namespaces: list[str]
    roles: list[str]
    exp: int
    family: str
    upstream_refresh: str
    verified_email: NotRequired[str]
    # A refresh token's place in its session's rotations (0 for the first).
    generation: NotRequired[int]
    # A code's: when its identity was resolved, the cutoff for revocations.
    since: NotRequired[int]
    held: NotRequired[dict[str, str]]
    # A refresh taken over from a process that died mid-spend.
    taken_over: NotRequired[bool]


class Device(TypedDict):
    """A device grant (device.py). `subject`… are empty until someone signs in
    on it; `ticket` is the sha256 of its one-time approval ticket."""

    id: str
    client_id: str
    subject: str
    org: str
    namespaces: list[str]
    roles: list[str]
    exp: int
    family: str
    upstream_refresh: str
    verified_email: NotRequired[str]
    user_code: str
    status: DeviceStatus
    address: str
    ticket: str
    held: NotRequired[dict[str, str]]


class SessionRetired(Exception):
    """A refresh token presented again after a refusal or a logout retired its
    session: nothing replaced it, so it is no theft, only an ended session."""

    def __init__(self, grant: Grant) -> None:
        super().__init__("retired refresh token presented again")
        self.grant = grant


class CodeReplayed(Exception):
    """A single-use code, refresh token or device code was presented after
    it was spent."""

    def __init__(self, grant: Grant | Device) -> None:
        super().__init__("spent credential presented again")
        self.grant = grant


def token_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class OAuthStore(Protocol):
    """What oauth.py and device.py need from the store. take_* spend a
    credential: None when it is unknown, expired or another client's (left
    unspent), CodeReplayed when it was spent; take_refresh raises
    SessionRetired for a token its session retired (a logout, a refusal). A
    save that finds the record changed since this request read it raises
    claims.Changed."""

    async def save_client(self, client_id: str, redirect_uris: list[str], name: str) -> None: ...
    async def get_client(self, client_id: str) -> dict[str, Any] | None: ...
    async def save_code(self, code: str, g: Grant) -> None: ...
    async def take_code(
        self, code: str, client_id: str, accept: Callable[[Grant], bool]
    ) -> Grant | None: ...
    async def save_refresh(self, token: str, g: Grant) -> None: ...
    async def take_refresh(self, token: str, client_id: str) -> Grant | None: ...
    async def retire_refresh(self, g: Grant) -> None: ...
    async def save_pending(
        self, state: str, data: dict[str, Any], ttl: int = PENDING_TTL
    ) -> None: ...
    async def take_pending(self, state: str) -> dict[str, Any] | None: ...
    async def pending(self, state: str) -> dict[str, Any] | None: ...
    async def use_once(self, key: str, expires_at: int) -> bool: ...
    async def save_device(self, d: Device) -> None: ...
    async def device(self, device_id: str) -> Device | None: ...
    async def device_by_user_code(self, user_code_id: str) -> Device | None: ...
    async def take_device(self, device_code: str) -> Device | None: ...
    async def owe_revocation(self, family: str, reason: str) -> None: ...
    async def session_ended(self, family: str) -> bool: ...


_CODE_FIELDS = (
    "client_id",
    "redirect_uri",
    "code_challenge",
    "subject",
    "org",
    "namespaces",
    "roles",
    "exp",
    "since",
    "family",
)
_DEVICE_FIELDS = (
    "id",
    "client_id",
    "subject",
    "org",
    "namespaces",
    "roles",
    "exp",
    "family",
    "user_code",
    "status",
    "address",
    "ticket",
)


def _record(g: Grant | Device, fields: tuple[str, ...], spent: bool) -> dict[str, Any]:
    """A grant as kept in Keeper: its IdP token sealed, and a nonce so no two
    versions are equal (claims.swap relies on it)."""
    record: dict[str, Any] = {f: g[f] for f in fields}  # type: ignore[literal-required]
    record["verified_email"] = g.get("verified_email", "")
    record["upstream_refresh"] = seal(UPSTREAM_PURPOSE, g["upstream_refresh"])
    return record | {"spent": spent, "nonce": claims.nonce()}


def _code(r: dict[str, Any]) -> Grant:
    g = {f: r[f] for f in _CODE_FIELDS}
    return cast(
        Grant,
        g
        | {
            "verified_email": r.get("verified_email", ""),
            "upstream_refresh": unseal(UPSTREAM_PURPOSE, r["upstream_refresh"]),
        },
    )


def _device(r: dict[str, Any]) -> Device:
    d = {f: r[f] for f in _DEVICE_FIELDS}
    return cast(
        Device,
        d
        | {
            "verified_email": r.get("verified_email", ""),
            "upstream_refresh": unseal(UPSTREAM_PURPOSE, r["upstream_refresh"]),
        },
    )


# Not `refresh`, the type a build without sign-in sessions keeps its refresh
# tokens under: that build would find these and take a spent one as live.
_REFRESH_TYPE = "session_refresh"


def _refresh_row(rid: str, g: Grant, version: int) -> dict[str, Any]:
    return {
        "record_type": _REFRESH_TYPE,
        "id": rid,
        "client_id": g["client_id"],
        "subject": g["subject"],
        "org": g["org"],
        "namespaces": list(g["namespaces"]),
        "roles": list(g["roles"]),
        "expires_at": int(g["exp"]),
        "family": g["family"],
        "generation": g.get("generation", 0),
        "verified_email": g.get("verified_email", ""),
        "upstream_refresh": seal(UPSTREAM_PURPOSE, g["upstream_refresh"]),
        "version": version,
    }


async def session_families(
    subject: str,
    *,
    deadline: float | None = None,
    ch: Any = None,
) -> dict[str, int]:
    """The sign-in sessions of `subject`, in any org, that hold a refresh token
    not yet expired, ended ones included: each family, and when its newest
    refresh token was written (unix seconds), which a refresh is judged by.
    With `deadline` it takes a bounded read; a fix to either branch goes to both."""
    from server.core.ch import get_client

    if deadline is not None:
        from server.core.ch_bounded import BoundedReadError, read_rows

        rows = await read_rows(
            f"SELECT family, toUnixTimestamp(max(created_at)) AS at FROM {_T} FINAL "
            "WHERE record_type = {t:String} AND subject = {s:String} AND family != '' "
            "AND expires_at > toUInt32(now()) GROUP BY family LIMIT 1025 FORMAT JSONEachRow",
            {"t": _REFRESH_TYPE, "s": subject},
            ch=ch or get_client(),
            deadline=deadline,
            row_bytes=512,
            total_bytes=256 * 1024,
            max_rows=1024,
            tag="cell.each.subject_sessions",
        )
        found: dict[str, int] = {}
        for row in rows:
            if (
                set(row) != {"family", "at"}
                or type(row["family"]) is not str
                or not row["family"]
                or row["family"] in found
                or type(row["at"]) is not int
                or not 0 <= row["at"] <= 2**32 - 1
            ):
                raise BoundedReadError("Malformed session-family view")
            found[row["family"]] = row["at"]
        return found
    rows = await get_client().query_all(
        f"SELECT family, toUnixTimestamp(max(created_at)) AS at FROM {_T} FINAL "
        "WHERE record_type = {t:String} AND subject = {s:String} AND family != '' "
        "AND expires_at > toUInt32(now()) GROUP BY family",
        params={"t": _REFRESH_TYPE, "s": subject},
    )
    return {str(r["family"]): int(r["at"]) for r in rows}


def _current(generation: int, rid: str) -> str:
    """A session key's value naming its current refresh token."""
    return f"{generation}:{rid}"


def _generation(value: str) -> int:
    return int(value.split(":", 1)[0])


_ABANDONED_S = 120  # past a refresh's deadline and put-back (oauth._REFRESH_DEADLINE_S)


def _abandoned(value: str) -> bool:
    """A spend begun this long ago never finished: its process died, or
    Keeper failed on its write and its undo."""
    _, kind, *rest = value.split(":")
    return kind == "spending" and time.time() - int(rest[0]) > _ABANDONED_S


def _held(g: Grant | Device, key: str) -> str | None:
    return g.get("held", {}).get(key)


class ClickHouseStore:
    """OAuth state in Keeper and loom.oauth_state: durable across restarts
    and replicas."""

    def _ch(self) -> Any:
        from server.core.ch import get_client

        return get_client()

    async def _get(self, key: str) -> str | None:
        return await claims.get(self._ch(), key)

    async def _swap(self, key: str, old: str | None, new: str, expires_at: int) -> str | None:
        return await claims.swap(self._ch(), key, old, new, expires_at)

    async def _load(self, key: str) -> tuple[dict[str, Any], str] | None:
        value = await self._get(key)
        return (json.loads(value), value) if value is not None else None

    async def _put(self, key: str, old: str | None, record: dict[str, Any]) -> str:
        """Write `record` (kept until its `exp`) over `old` (None: a new key);
        the value written. Raises claims.Changed when someone else changed it
        first."""
        new = json.dumps(record)
        if await self._swap(key, old, new, record["exp"]) != new:
            raise claims.Changed(key)
        return new

    async def save_client(self, client_id: str, redirect_uris: list[str], name: str) -> None:
        await self._ch().insert(
            _T,
            [
                {
                    "record_type": "client",
                    "id": client_id,
                    "redirect_uris": list(redirect_uris),
                    "client_name": name,
                    "version": time.time_ns(),
                }
            ],
        )

    async def get_client(self, client_id: str) -> dict[str, Any] | None:
        from server.core.ch import own_write_reads

        with own_write_reads():  # /register may have landed on another replica
            row = await self._ch().query_one(
                f"SELECT redirect_uris, client_name FROM {_T} FINAL "
                "WHERE record_type = 'client' AND id = {id:String} AND consumed = 0 LIMIT 1",
                params={"id": client_id},
            )
        if not row:
            return None
        return {"redirect_uris": list(row["redirect_uris"]), "client_name": row["client_name"]}

    async def save_code(self, code: str, g: Grant) -> None:
        """A new code, or a spent one put back."""
        key = f"code:{token_id(code)}"
        await self._put(key, _held(g, key), _record(g, _CODE_FIELDS, spent=False))

    async def take_code(
        self, code: str, client_id: str, accept: Callable[[Grant], bool]
    ) -> Grant | None:
        """`accept` (the redirect URI and PKCE verifier match) is checked before
        the spend, like the client: a code presented wrongly is left unspent."""
        key = f"code:{token_id(code)}"
        loaded = await self._load(key)
        if loaded is None or loaded[0]["exp"] < int(time.time()):
            return None
        record, value = loaded
        grant = _code(record)
        if grant["client_id"] != client_id or not accept(grant):
            return None
        if record["spent"]:
            raise CodeReplayed(grant)
        try:
            spent = await self._put(key, value, {**record, "spent": True, "nonce": claims.nonce()})
        except claims.Changed:
            await self._raise_if_spent(key, grant)
            raise
        return {**grant, "held": {key: spent}}

    async def save_refresh(self, token: str, g: Grant) -> None:
        """Make `token` its session's current refresh token: a new session's
        first, the next in a rotation, or a spent one put back. Its grant is
        written before the token is handed out."""
        rid = token_id(token)
        await self._save_refresh_grant(rid, g)
        key = f"family:{g['family']}"
        current = _current(g.get("generation", 0), rid)
        if await self._swap(key, _held(g, key), current, g["exp"]) != current:
            raise claims.Changed(key)

    async def _save_refresh_grant(self, rid: str, g: Grant) -> None:
        from server.core.ch import own_write_reads

        # Past the stored row, whichever replica's clock wrote it: a grant put
        # back with the IdP token it rotated must win under FINAL.
        with own_write_reads():
            row = await self._ch().query_one(
                f"SELECT max(version) AS v FROM {_T} "
                "WHERE record_type = {t:String} AND id = {id:String}",
                params={"t": _REFRESH_TYPE, "id": rid},
            )
        version = max(time.time_ns(), int((row or {}).get("v") or 0) + 1)
        await self._ch().insert(_T, [_refresh_row(rid, g, version)])

    async def _refresh_grant(self, rid: str) -> Grant | None:
        from server.core.ch import own_write_reads

        with own_write_reads():  # handed out a moment ago, maybe through another replica
            row = await self._ch().query_one(
                f"""SELECT client_id, subject, org, namespaces, roles, expires_at, family,
                           generation, upstream_refresh, verified_email
                    FROM {_T} FINAL
                    WHERE record_type = {{t:String}} AND id = {{id:String}} LIMIT 1""",
                params={"t": _REFRESH_TYPE, "id": rid},
            )
        if not row:
            return None
        return {
            "client_id": row["client_id"],
            "redirect_uri": "",
            "code_challenge": "",
            "subject": row["subject"],
            "org": row["org"],
            "namespaces": list(row["namespaces"]),
            "roles": list(row["roles"]),
            "exp": int(row["expires_at"]),
            "family": row["family"],
            "generation": int(row["generation"]),
            "verified_email": row.get("verified_email", ""),
            "upstream_refresh": unseal(UPSTREAM_PURPOSE, row["upstream_refresh"]),
        }

    async def take_refresh(self, token: str, client_id: str) -> Grant | None:
        rid = token_id(token)
        grant = await self._refresh_grant(rid)
        if grant is None or grant["exp"] < int(time.time()) or grant["client_id"] != client_id:
            return None
        key = f"family:{grant['family']}"
        generation = grant.get("generation", 0)
        spending = f"{generation}:spending:{int(time.time())}:{claims.nonce()}"
        now = await self._swap(key, _current(generation, rid), spending, grant["exp"])
        if now == spending:
            return {**grant, "held": {key: spending}}
        if now is None:
            return None  # the session's key is gone: it has expired
        if now == _current(generation + 1, "ended"):
            raise SessionRetired(grant)  # a client asking twice is refused, not taken for a theft
        # A read may lag behind Keeper, never run ahead of it: a later
        # generation seen is one that was issued, so this token was spent.
        if _generation(now) > generation:
            raise CodeReplayed(grant)
        if _generation(now) == generation and _abandoned(now):
            # Its process died before the next token was saved, so none was
            # handed out: this token is still the session's. One presenter
            # takes the spend over. (A put-back after an IdP outage drops the
            # mark, so a refusal after that reads as the IdP's.)
            if await self._swap(key, now, spending, grant["exp"]) == spending:
                return {**grant, "held": {key: spending}, "taken_over": True}
        raise claims.Busy(f"{key} is being spent")  # or this read is behind: retry

    async def retire_refresh(self, g: Grant) -> None:
        """A spent token that no token replaces (logout, a refusal): its
        session key moves on, so presenting it again reads as spent."""
        key = f"family:{g['family']}"
        ended = _current(g.get("generation", 0) + 1, "ended")
        await self._swap(key, _held(g, key), ended, g["exp"])

    async def save_pending(self, state: str, data: dict[str, Any], ttl: int = PENDING_TTL) -> None:
        exp = int(time.time()) + ttl
        record = {"data": data, "exp": exp, "spent": False, "nonce": claims.nonce()}
        await self._put(f"pending:{state}", None, record)

    async def _live_pending(self, key: str) -> tuple[dict[str, Any], str] | None:
        loaded = await self._load(key)
        if loaded is None or loaded[0]["spent"] or loaded[0]["exp"] < int(time.time()):
            return None
        return loaded

    async def pending(self, state: str) -> dict[str, Any] | None:
        """The record `take_pending` would spend, left unspent."""
        loaded = await self._live_pending(f"pending:{state}")
        if loaded is None:
            return None
        data: dict[str, Any] = loaded[0]["data"]
        return data

    async def take_pending(self, state: str) -> dict[str, Any] | None:
        key = f"pending:{state}"
        loaded = await self._live_pending(key)
        if loaded is None:
            return None
        record, value = loaded
        try:
            await self._put(key, value, {**record, "spent": True, "nonce": claims.nonce()})
        except claims.Changed:
            return None  # the approval submitted twice: the other submit answers
        data: dict[str, Any] = record["data"]
        return data

    async def use_once(self, key: str, expires_at: int) -> bool:
        """Mark `key` used until `expires_at`; False if it already was."""
        mark = f"used:{claims.nonce()}"
        return await self._swap(key, None, mark, expires_at) == mark

    async def owe_revocation(self, family: str, reason: str) -> None:
        """Record that the session must be revoked: the revocation itself did
        not land. revocation.refresh() counts the family as revoked from it."""
        await self._ch().insert(
            _T,
            [
                {
                    "record_type": "revocation_owed",
                    "id": family,
                    "client_name": reason,  # a revocation_owed row's reason
                    "expires_at": int(time.time()) + 30 * 86400,
                    "version": time.time_ns(),
                }
            ],
        )

    async def session_ended(self, family: str) -> bool:
        """Whether the session is revoked or owed its revocation, read from
        storage rather than this process's revocation snapshot."""
        from server.auth.revocation import revoked_outright

        return await revoked_outright(family)

    async def save_device(self, d: Device) -> None:
        """A new device grant, or its next step (from the version this
        request read), or a redeemed one put back."""
        key = f"device:{d['id']}"
        held = _held(d, key)
        if held is None:  # new: its user code leads to it
            await self._put(f"user_code:{d['user_code']}", None, {"id": d["id"], "exp": d["exp"]})
        await self._put(key, held, _record(d, _DEVICE_FIELDS, spent=False))

    async def _device(self, device_id: str) -> tuple[Device, dict[str, Any]] | None:
        key = f"device:{device_id}"
        loaded = await self._load(key)
        if loaded is None:
            return None
        record, value = loaded
        return {**_device(record), "held": {key: value}}, record

    async def device(self, device_id: str) -> Device | None:
        found = await self._device(device_id)
        return found[0] if found and not found[1]["spent"] else None

    async def device_by_user_code(self, user_code_id: str) -> Device | None:
        """The unexpired device grant whose user code keys to this: pending,
        decided, or already collected by the terminal."""
        pointer = await self._load(f"user_code:{user_code_id}")
        found = await self._device(pointer[0]["id"]) if pointer else None
        if found is None or found[0]["exp"] < int(time.time()):
            return None
        return found[0]

    async def take_device(self, device_code: str) -> Device | None:
        """The device grant as the polling client sees it. An approved or
        denied grant is spent by this read; a pending one is not."""
        found = await self._device(token_id(device_code))
        if found is None:
            return None
        d, record = found
        if d["exp"] < int(time.time()):
            return d  # expired: the poller hears so, spent or not
        if record["spent"]:
            raise CodeReplayed(d)
        if d["status"] == "pending":
            return d
        key = f"device:{d['id']}"
        try:
            spent = await self._put(
                key, d["held"][key], {**record, "spent": True, "nonce": claims.nonce()}
            )
        except claims.Changed:
            await self._raise_if_spent(key, d)
            raise
        return {**d, "held": {key: spent}}

    async def _raise_if_spent(self, key: str, grant: Grant | Device) -> None:
        """After losing a spend: a replay if another request spent it, else
        (a change undone, a step taken meanwhile) the request just retries."""
        loaded = await self._load(key)
        if loaded is not None and loaded[0]["spent"]:
            raise CodeReplayed(grant)
