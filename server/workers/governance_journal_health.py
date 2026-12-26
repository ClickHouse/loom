"""Whether the governance journal keeps the recovery target: a store, outside ClickHouse's
failure domain, reachable and showing no fault, with a drainer that passed in the last
minute, read the outbox and could append, and no outbox row waiting past a minute. Read by
readiness (not required: an outage keeps serving), by `ops.health` for a platform admin,
by `loom doctor` and by the Health dashboard's row."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, NamedTuple

from server.core import backup_points, object_store, pg, readiness
from server.core import governance_journal_store as journal_store
from server.core.datetimes import to_naive_utc
from server.settings import settings
from server.workers import status, status_store
from server.workers.governance_journal_drainer import WORKER

# not a setting: a drainer pass older than this, or an outbox row waiting longer, fails
# the check; the drainer runs every 5 s
STALE_S: Final = 60
# The drainer passes the check reads: any older one is stale already.
PASS_WINDOW: Final = timedelta(minutes=10)
STORE_DOCS: Final = "docs/operations/backup-and-recovery.md#governance-journal-store"
ALERT_DOCS: Final = "docs/operations/alerts.md#loomgovernancejournalfailing"
UNAVAILABLE: Final = "governance_journal_unavailable"
NO_STORE: Final = "recovery target not met: no governance journal store"
NO_DOMAIN: Final = (
    "recovery target not met: the journal store's failure domain is not declared "
    "(governance_journal_failure_domain)"
)
SHARED_DOMAIN: Final = (
    "recovery target not met: the journal store shares ClickHouse's failure domain "
    "(governance_journal_failure_domain)"
)
NO_PASS: Final = f"{UNAVAILABLE}: no drainer pass in the last {STALE_S} s"
UNREAD_PASS: Final = f"{NO_PASS} (the worker status store could not be read)"
KEY_GONE: Final = (
    f"{UNAVAILABLE}: the audit key the journal signs under has no private part, so the "
    "record of its rotation cannot be co-signed"
)
STORE_FAULT: Final = (
    f"{UNAVAILABLE}: the journal store shows a record written over, removed or out of its "
    "chain (the drainer's last error names it)"
)
STORE_FAILED: Final = (
    f"{UNAVAILABLE}: the drainer's last pass could not append to the journal store (the "
    "drainer's last error names why)"
)
UNMEASURED: Final = f"{UNAVAILABLE}: the drainer's last pass could not read the outbox"
POSTGRES_LIMITATION: Final = (
    "covers restores of ClickHouse only; a restore of this Postgres to an earlier point "
    "replays no journal"
)
# Each reason's repair, keyed by the reason where it is one fixed text, else by a word:
# "unreachable" and "fault" for a failed store read, whose reason quotes the failure
# (`_store_failure`; "fault" also for STORE_FAULT), "no_pass" for NO_PASS and
# UNREAD_PASS, and "waiting" for a row waiting, whose reason counts its seconds.
REPAIRS: Final = {
    NO_STORE: "set governance_journal_store, or configure the document bucket "
    f"(document_object_store) so the journal can use it; see {STORE_DOCS}",
    NO_DOMAIN: "set governance_journal_failure_domain to the zone, account or cluster the "
    f"journal store runs in, outside ClickHouse's; see {STORE_DOCS}",
    SHARED_DOMAIN: "move the journal store outside ClickHouse's failure domain, then set "
    f"governance_journal_failure_domain to where it runs; see {STORE_DOCS}",
    "unreachable": "check the journal store's credentials and network from this server; "
    f"see {STORE_DOCS}",
    "no_pass": "check that a workers process runs (LOOM_BACKGROUND_WORKERS) and holds the "
    "workers lease, under which it runs the drainer, and that the drainer's pass takes the "
    f"governance_journal_drain lease; see {ALERT_DOCS}",
    STORE_FAILED: "check the journal store's credentials, network and, on a bucket, object "
    "lock from a workers process, and that the audit key opens there; the drainer's last "
    f"error is on its row in /v1/admin/workers.status; see {ALERT_DOCS}",
    "waiting": "the drainer's passes fail before they append the row, or fall behind: its "
    f"last error is on its row in /v1/admin/workers.status; see {ALERT_DOCS}",
    UNMEASURED: "check ClickHouse, or Postgres under the Postgres memory authority, from the "
    "workers process; the drainer's last error is on its row in /v1/admin/workers.status; "
    f"see {ALERT_DOCS}",
    KEY_GONE: "restore the retired audit key's private part from a backup of loom.audit_keys "
    f"taken before it was blanked, so the drainer can append its rotation; see {ALERT_DOCS}",
    "fault": "nothing appends until the store is repaired: run loom governance-journal export "
    "--out DIR to name the first record it breaks, then repair the store as the alert's "
    f"runbook says; see {ALERT_DOCS}",
}


@dataclass(frozen=True)
class JournalHealth:
    store: Literal["bucket", "postgres"] | None
    reachable: bool  # the store answered: its setup can be read
    ok: bool
    reason: str  # '' when the recovery target is met and the journal drains
    repair: str  # what to do about `reason`, with the docs anchor; '' with no reason
    failure_domain: str
    genesis_appended_at: datetime | None
    coverage_start: datetime | None
    current_kid: str | None
    head_seq: int | None
    oldest_undrained_seconds: int | None
    lag_seconds: int | None
    first_covered_point: datetime | None  # the first backup after the coverage start
    recovery_target: Literal["met", "not_met"]
    limitation: str

    def status(self) -> Literal["ok", "warn", "fail"]:
        """`fail` when the journal is unavailable, `warn` for a recovery target not met."""
        if self.reason.startswith(UNAVAILABLE):
            return "fail"
        return "warn" if self.reason else "ok"

    def detail(self) -> str:
        """One sentence for a reader: where the journal is, its genesis and coverage, the
        failure domain and the first covered restore point."""
        if self.store is None:
            return self.reason
        where = "the document bucket" if self.store == "bucket" else "Postgres"
        parts = [f"journal on {where}"]
        if self.genesis_appended_at is not None:
            parts.append(f"genesis {_minute(self.genesis_appended_at)}")
        else:
            parts.append("no genesis yet")
        if self.coverage_start is not None:
            parts.append(f"coverage from {_minute(self.coverage_start)}")
        parts.append(f"failure domain {self.failure_domain or 'not declared'}")
        point = _minute(self.first_covered_point) if self.first_covered_point else "none yet"
        text = ", ".join(parts) + f"; first covered restore point: {point}"
        return f"{text}; {self.reason}" if self.reason else text


def _minute(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")


@dataclass
class _Genesis:
    """The genesis as this process read it once, by store kind."""

    appended_at: datetime
    coverage_start: datetime | None


_GENESIS: dict[str, _Genesis] = {}


def _reset_for_tests() -> None:
    _GENESIS.clear()


async def _genesis(st: journal_store.JournalStore) -> _Genesis | None:
    if st.kind in _GENESIS:
        return _GENESIS[st.kind]
    record = await st.genesis()
    if record is None:
        return None
    start = journal_store.control_body(record).get("coverage_start")
    found = _Genesis(
        record.appended_at, journal_store.parse_time(start) if isinstance(start, str) else None
    )
    _GENESIS[st.kind] = found
    return found


async def _first_covered_point(start: datetime | None, ch: Any) -> datetime | None:
    """The first completed governance backup at or after the coverage start: the oldest
    point a restore can replay the journal from. None when there is none or it is unread."""
    if start is None:
        return None
    try:
        point = await backup_points.first_completed("governance", after=to_naive_utc(start), ch=ch)
    except Exception:  # noqa: BLE001 — an unread backup record reads as no covered point
        return None
    return point.replace(tzinfo=UTC) if point else None


def _domain_reason(domain: str) -> str:
    if not domain.strip():
        return NO_DOMAIN
    return SHARED_DOMAIN if domain.strip().lower() == "clickhouse" else ""


class _Failure(NamedTuple):
    """A failed store read: the check's reason and repair, and whether the store answered
    (it shows a fault) or not (an outage)."""

    reason: str
    repair: str
    reachable: bool


def _store_failure(e: BaseException) -> _Failure:
    reason = f"{UNAVAILABLE}: {journal_store.reason(e)}"
    if isinstance(e, journal_store.JournalFault):
        return _Failure(reason, REPAIRS["fault"], True)
    return _Failure(reason, REPAIRS["unreachable"], False)


async def health(*, ch: Any = None) -> JournalHealth:
    """The journal's state now. Never raises: a failed read is the reason."""
    kind = journal_store.configured()
    domain = settings.governance_journal_failure_domain
    base: dict[str, Any] = {
        "failure_domain": domain,
        "genesis_appended_at": None,
        "coverage_start": None,
        "current_kid": None,
        "head_seq": None,
        "oldest_undrained_seconds": None,
        "lag_seconds": None,
        "first_covered_point": None,
        "limitation": POSTGRES_LIMITATION if kind == "postgres" else "",
    }
    if not kind:
        return JournalHealth(
            store=None,
            reachable=False,
            ok=False,
            reason=NO_STORE,
            repair=REPAIRS[NO_STORE],
            recovery_target="not_met",
            **base,
        )
    domain_reason = _domain_reason(domain)
    target: Literal["met", "not_met"] = "not_met" if domain_reason else "met"

    def answer(ok: bool, reason: str, repair: str, reachable: bool = True) -> JournalHealth:
        return JournalHealth(
            store=kind or None,
            reachable=reachable,
            ok=ok,
            reason=reason,
            repair=repair,
            recovery_target=target,
            **base,
        )

    st = journal_store.open_store(kind, read_only=True)
    assert st is not None  # a configured kind opens
    # A failed store read is the answer once what still reads is in: the genesis past a
    # fault the store shows, and the drainer's counts past either, which the alert fires on.
    failure: _Failure | None = None
    try:
        await st.ping()
    except Exception as e:  # noqa: BLE001 — a failed store read is this check's answer
        failure = _store_failure(e)
    if failure is None or failure.reachable:
        try:
            genesis = await _genesis(st)
            if genesis is not None:
                base["genesis_appended_at"] = genesis.appended_at
                base["coverage_start"] = genesis.coverage_start
                base["first_covered_point"] = await _first_covered_point(genesis.coverage_start, ch)
                base["current_kid"] = (await st.key_history()).current_kid()
        except Exception as e:  # noqa: BLE001 — a failed store read is this check's answer
            failure = failure or _store_failure(e)
    try:
        # The lease holder's passes: one that stood aside for the lease declares no counts.
        finished, detail = await status_store.newest_pass(
            WORKER, within=PASS_WINDOW, counted="configured", ch=ch
        )
    except Exception:  # noqa: BLE001 — an unread status store fails closed
        return answer(False, *(failure or _Failure(UNREAD_PASS, REPAIRS["no_pass"], True)))
    counts = status.stored_public_counts(WORKER, detail)
    base["head_seq"] = counts.get("head_seq")
    base["oldest_undrained_seconds"] = counts.get("oldest_undrained_seconds")
    base["lag_seconds"] = counts.get("lag_seconds")
    if failure is not None:
        return answer(False, *failure)
    if finished is None or (datetime.now(UTC) - finished).total_seconds() > STALE_S:
        return answer(False, NO_PASS, REPAIRS["no_pass"])
    if counts.get("audit_key_gone"):
        return answer(False, KEY_GONE, REPAIRS[KEY_GONE])
    if counts.get("store_fault"):
        return answer(False, STORE_FAULT, REPAIRS["fault"])
    if counts.get("store_failed"):
        # A store that answers reads and refuses writes (a bucket without object lock)
        # fails here, before any row has waited a minute.
        return answer(False, STORE_FAILED, REPAIRS[STORE_FAILED])
    waited = counts.get("oldest_undrained_seconds")
    if waited is None and not counts.get("genesis_waiting"):
        # A pass declares the wait only once it read the outbox: one that failed to has none.
        return answer(False, UNMEASURED, REPAIRS[UNMEASURED])
    if (waited or 0) > STALE_S:
        reason = f"{UNAVAILABLE}: an outbox row has waited {waited} s"
        return answer(False, reason, REPAIRS["waiting"])
    if domain_reason:
        return answer(True, domain_reason, REPAIRS[domain_reason])
    return answer(True, "", "")


async def readiness_check() -> readiness.CheckResult:
    h = await health()
    return readiness.result(h.ok, h.reason)


# The store's own setup, which `loom doctor` checks beside `health`.
PG_TRIGGERS: Final = (
    "SELECT tgname FROM pg_trigger "
    "WHERE tgrelid = 'loom.governance_journal'::regclass AND NOT tgisinternal"
)
# The privileges the server's role needs for the drain, `loom secrets reseal` and the key
# retirement of `loom backup run`: on the journal, which another role may own, and on its
# head and key tables, which stay its own.
PG_NEEDED: Final = (
    ("loom.governance_journal", "SELECT"),
    ("loom.governance_journal", "INSERT"),
    ("loom.governance_journal_head", "SELECT"),
    ("loom.governance_journal_head", "UPDATE"),
    ("loom.governance_journal_keys", "SELECT"),
    ("loom.governance_journal_keys", "INSERT"),
    ("loom.governance_journal_keys", "UPDATE"),
    ("loom.governance_journal_keys", "DELETE"),
)
# Whether the server's role owns the journal table, and holds each of PG_NEEDED.
PG_PRIVILEGES: Final = (
    "SELECT tableowner = current_user AS owned, "
    + ", ".join(
        f"has_table_privilege('{table}', '{privilege}') AS p{i}"
        for i, (table, privilege) in enumerate(PG_NEEDED)
    )
    + " FROM pg_tables WHERE schemaname = 'loom' AND tablename = 'governance_journal'"
)
_TRIGGERS: Final = ("governance_journal_no_change", "governance_journal_no_truncate")


async def store_setup(kind: Literal["bucket", "postgres"]) -> list[tuple[str, str]]:
    """(FAIL, WARN or PASS, text) for each part of the store's setup: on a bucket, object
    lock with no default retention, versioning and the create-if-absent refusal (the
    `document_bucket_lifecycle` doctor line grades how long noncurrent versions stay); on
    Postgres, both append-only triggers, a table owner that is not the server's role, and
    the server role's privileges."""
    if kind == "postgres":
        return await _postgres_setup()
    return await _bucket_setup()


async def _postgres_setup() -> list[tuple[str, str]]:
    found = {str(r["tgname"]) for r in await pg.fetch(PG_TRIGGERS)}
    missing = [t for t in _TRIGGERS if t not in found]
    lines = [
        ("FAIL", f"append-only triggers missing: {', '.join(missing)}")
        if missing
        else ("PASS", "append-only triggers present")
    ]
    row = await pg.fetchrow(PG_PRIVILEGES)
    if row is None:
        lines.append(
            ("FAIL", f"loom.governance_journal is missing; run loom migrate; see {STORE_DOCS}")
        )
        return lines
    lacking = [f"{p} on {t}" for i, (t, p) in enumerate(PG_NEEDED) if not row[f"p{i}"]]
    if lacking:
        lines.append(
            (
                "FAIL",
                f"the server's role lacks {', '.join(lacking)}: grant it to the role; "
                f"see {STORE_DOCS}",
            )
        )
    elif row["owned"]:
        lines.append(
            (
                "WARN",
                "the server's role owns loom.governance_journal and could disable its "
                "triggers: give the table to another role and grant the server's role SELECT "
                f"and INSERT on it; see {STORE_DOCS}",
            )
        )
    else:
        lines.append(("PASS", "loom.governance_journal is owned by another role"))
    lines.append(("PASS", POSTGRES_LIMITATION))
    return lines


async def _bucket_setup() -> list[tuple[str, str]]:
    bucket = settings.document_s3_bucket
    lines: list[tuple[str, str]] = []
    try:
        lines.append(_lock_line(await object_store.object_lock_async(bucket)))
    except Exception as e:  # noqa: BLE001 — an unread configuration is its own line
        lines.append(("FAIL", f"the bucket's object lock was not read ({type(e).__name__})"))
    rules = await object_store.bucket_rules_async(bucket, object_store.root_prefix())
    if rules.versioned:
        lines.append(("PASS", "versioning enabled"))
    elif rules.error:
        lines.append(("WARN", f"the bucket's versioning was not read ({rules.error})"))
    else:
        lines.append(("FAIL", f"versioning is not enabled on the bucket; see {STORE_DOCS}"))
    st = journal_store.open_store("bucket")
    assert st is not None
    try:
        await st.ping()  # the first ping of a process checks the create-if-absent refusal
    except Exception as e:  # noqa: BLE001 — the refusal's answer is this line
        lines.append(("FAIL", f"{journal_store.reason(e)}; see {STORE_DOCS}"))
    else:
        lines.append(("PASS", "the bucket refuses a second create-if-absent write"))
    return lines


def _lock_line(lock: dict[str, Any]) -> tuple[str, str]:
    if lock.get("ObjectLockEnabled") != "Enabled":
        return ("FAIL", f"object lock is not enabled on the bucket; see {STORE_DOCS}")
    if lock.get("Rule"):
        return (
            "FAIL",
            "the bucket has a default retention rule, which would lock document originals; "
            f"remove it; see {STORE_DOCS}",
        )
    return ("PASS", "object lock enabled, no default retention")
