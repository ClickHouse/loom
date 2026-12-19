"""The checks a ClickHouse registration passes before anything is stored.

An add or a rotate runs them on the candidate it would store, before it takes the
namespace's claim, so a slow target never holds the claim. Items 1 to 3 run first and stop
at the first failure, since each later item needs a connection: the host and each replica
host vetted through `registrations.vet` (1), TLS unless every address is loopback (2), and
a login that reads the server's version (3). A failed login is told apart by the driver's
exception type and ClickHouse's code only, in fixed words: the driver's text can name the
login and the address.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass
from typing import Any

import aiohttp
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.core.errors import ValidationError
from server.core.schema.preflight import AUTH_FAILED
from server.live.app import registrations
from server.live.domain import checks
from server.live.domain.checks import CheckResult
from server.live.domain.model import Limits, SourceRow
from server.live.store import remote_clickhouse

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Candidate:
    """What an add or a rotate would store, without the secret."""

    # The org whose registration it is: item 1 vets its hosts for it.
    org: str
    engine: str
    credential_mode: str
    engine_json: str
    host: str
    port: int
    secure: bool
    database: str
    login: str
    replica_hosts: tuple[str, ...]
    objects: tuple[str, ...]
    cluster_reads: bool
    limits: Limits

    def connection(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "secure": self.secure,
            "database": self.database,
            "login": self.login,
        }


def target(c: Candidate | SourceRow) -> tuple[Any, ...]:
    """Where, and as whom, a stored secret goes: a credential-less re-add may not change
    it."""
    return (c.engine, c.host, c.port, c.secure, c.login, tuple(sorted(c.replica_hosts)))


def candidate_of(row: SourceRow) -> Candidate:
    """The candidate a stored registration holds, for a rotate."""
    return Candidate(
        org=row.org,
        engine=row.engine,
        credential_mode=row.credential_mode,
        engine_json=row.engine_json,
        host=row.host,
        port=row.port,
        secure=row.secure,
        database=row.database,
        login=row.login,
        replica_hosts=row.replica_hosts,
        objects=row.objects,
        cluster_reads=row.cluster_reads,
        limits=row.limits,
    )


def _login_refusal(e: DatabaseError | TimeoutError) -> str:
    if isinstance(e, TimeoutError):
        return checks.LOGIN_UNREACHABLE
    if e.code in AUTH_FAILED:
        return checks.LOGIN_REFUSED
    # The driver raises OperationalError from its transport's error for an address with no
    # route, a refused or dropped connection, a failed TLS handshake and a timeout.
    if isinstance(e, OperationalError) and isinstance(
        e.__cause__, aiohttp.ClientConnectionError | TimeoutError
    ):
        return checks.LOGIN_UNREACHABLE
    return checks.LOGIN_FAILED


async def run_connect_checks(c: Candidate, password: str) -> tuple[list[CheckResult], str, str]:
    """Items 1 to 3: (results, the server's version, the address the login reached),
    stopping at the first failure."""
    addresses: list[str] = []
    for host in (c.host, *c.replica_hosts):
        refusal, address = await registrations.vet(c.org, host)
        if refusal:
            return [checks.result("host", False, detail=refusal)], "", ""
        addresses.append(address)
    results = [checks.result("host", True)]
    if not (c.secure or all(ipaddress.ip_address(a).is_loopback for a in addresses)):
        return [*results, checks.result("tls", False)], "", ""
    results.append(checks.result("tls", True))
    try:
        async with remote_clickhouse.connection(
            c.connection(), password=password, address=addresses[0]
        ) as client:
            answer = await remote_clickhouse.query(client, "SELECT version() AS v")
    except (DatabaseError, TimeoutError) as e:
        log.info("live source login failed: %s", type(e).__name__)
        return [*results, checks.result("login", False, detail=_login_refusal(e))], "", ""
    except Exception as e:  # noqa: BLE001 — the driver's text can hold the login; its type is logged
        log.warning("live source login failed: %s", type(e).__name__)
        raise ValidationError(checks.LOGIN_FAILED) from None
    version = str(answer[0].get("v", "")) if answer else ""
    return [*results, checks.result("login", True)], version, addresses[0]


async def run_full(
    c: Candidate, password: str, *, principal: str
) -> tuple[list[CheckResult], str, str]:
    """The ClickHouse checklist before the golden check: (results, the server's version,
    the objects' description as JSON)."""
    results, version, _ = await run_connect_checks(c, password)
    return results, version, "[]"
