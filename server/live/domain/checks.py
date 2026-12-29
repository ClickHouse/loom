"""The checks a registration passes before it serves: each item's fixed words, the results
a checklist run gives, and the state they put the registration in.

A ClickHouse registration's items are numbered 1 to 12 in the order they run: the host
(1), TLS (2) and the login (3) before anything is read, the user's read-only posture and
its objects next (4 to 10), the operator's live settings profile when one is named (11),
and the approved operations' golden parameters (12) last. A Postgres registration's are
numbered 1 to 14: the same host, TLS and login items, the role's posture and its tables
(4 to 13), and the golden check (14). A PromQL registration's are numbered 1 to 8: the
same host and TLS items, the credential, a query, the tenant header, the enforced
matchers, the caps and the golden check. A code names one item in every one of these
engines, with the same words; only its number is the engine's. A mapped registration's
are numbered 1 to 4, in words of their own: the source worker configured, the live
profile approved, the account profile approved and the golden check, whose code is
`golden` there too. A refusal names each failing item in a fixed sentence, never the
target's own text, and gives the statement the owner runs to fix it.

The read-only items judge the user by what the server itself answers: a trial statement
that sets a limit past its pinned value must be refused by the server, and its `SETTINGS`
are in the statement's text, built from the constant names here and a value Loom computes,
so neither a caller's input nor the client library's own setting checks decide it.
"""

from __future__ import annotations

import ipaddress
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Literal, cast

from server.live.domain.model import COLUMN_PATTERN, OBJECT_PATTERN, CheckState, JsonValue

CheckCode = Literal[
    "host",
    "tls",
    "login",
    "readonly",
    "ddl",
    "limits",
    "grants",
    "quota",
    "sent_settings",
    "objects",
    "profile",
    "golden",
    "pg_read_only_default",
    "pg_role_attributes",
    "pg_listed_roles",
    "pg_write_privileges",
    "pg_select_outside_objects",
    "pg_schema_create",
    "pg_other_hosts",
    "pg_statement_timeout",
    "pg_connection_limit",
    "pg_objects",
    "promql_login",
    "promql_query_api",
    "promql_tenant_header",
    "promql_matchers",
    "promql_caps",
    "worker_configured",
    "profile_approved",
    "account_profile_approved",
]

# The login's three refusals, by what the connection answered.
LOGIN_REFUSED: Final = "The target refused the login."
LOGIN_UNREACHABLE: Final = "The target could not be reached."
LOGIN_FAILED: Final = "The login failed."
# The login's refusal when no connection was tried: no root opens the stored credential.
CREDENTIAL_UNOPENED: Final = "The stored credential cannot be opened."
CERTIFICATE_INVALID: Final = "The server's certificate is not valid for the host."
# The login's result when no new login ran: the run borrowed a connection that another
# login opened. It fails, so a path that kept it would refuse; `judged` takes it out.
LOGIN_UNJUDGED: Final = "No new login was tried."
# A metrics API's credential item's refusals: the API answered and refused the
# credential, it answered no build information, or basic auth was set with no login.
PROMQL_REFUSED: Final = "The metrics API refused the credential."
PROMQL_NO_BUILD: Final = "The metrics API did not answer its build information."
PROMQL_NO_LOGIN: Final = "Basic auth needs a login."

# A fix statement's placeholders, filled from the login and the item's subject.
_LOGIN = "<login>"
_OBJECT = "<db>.<table>"
_DETAIL = "{detail}"
_PROFILE = "<profile>"
# The golden item's refusal names the operation that failed.
_OPERATION = "{operation}"


@dataclass(frozen=True, slots=True)
class CheckItem:
    code: CheckCode
    # The item's number in its engine's checklist.
    number: int
    # What a passing item says.
    title: str
    # What a failing item says: one capitalised sentence with no number, where `{detail}`
    # stands for the fixed words the failing check gives (`CheckResult.detail`), and
    # `{operation}` for the operation it failed on.
    refusal: str
    # The statement or setting the owner runs to fix it; "" when none.
    fix: str = ""


CHECK_ITEMS: Final[Mapping[str, CheckItem]] = {
    i.code: i
    for i in (
        CheckItem(
            "host",
            1,
            "The host resolves to an address Loom may reach",
            "The host is refused: {detail}.",
        ),
        CheckItem(
            "tls",
            2,
            "The connection uses TLS, or is a plain connection to a loopback address",
            "The connection must use TLS (secure: true); a plain connection is allowed only to "
            "a loopback address.",
        ),
        CheckItem("login", 3, "The target accepts the login", _DETAIL),
        CheckItem(
            "readonly",
            4,
            "The user is read-only and cannot leave read-only mode",
            "The user is not read-only, or can leave read-only mode.",
            "ALTER USER <login> SETTINGS readonly = 1 CONST",
        ),
        CheckItem(
            "ddl",
            5,
            "The user cannot run DDL",
            "The user may run DDL (allow_ddl = 1).",
            "allow_ddl = 0 CONST in the user's settings profile",
        ),
        CheckItem(
            "limits",
            6,
            "The user's limits are pinned, with overflow mode throw",
            "These settings must be pinned, with overflow mode throw: {detail}.",
            "the named settings with CONST or MAX in the user's settings profile, each "
            "overflow mode 'throw' CONST, and cancel_http_readonly_queries_on_client_close = 1",
        ),
        # Its sentence and fix name what the user holds beyond read access (`grants_refusal`).
        CheckItem("grants", 7, "The user holds read access only", _DETAIL),
        CheckItem(
            "quota",
            8,
            "A quota bounds the user's queries and reads",
            "The user has no quota bounding its queries and reads.",
            "CREATE QUOTA loom_live KEYED BY client_key, user_name FOR INTERVAL 1 hour "
            "MAX queries = ..., read_rows = ... TO <login>",
        ),
        CheckItem(
            "sent_settings",
            9,
            "The user can change every setting Loom sends",
            "The user cannot change {detail}, which Loom sends on every statement.",
            "CHANGEABLE_IN_READONLY constraints for the named settings in the user's "
            "settings profile",
        ),
        CheckItem(
            "objects",
            10,
            "Every allowed object can be read",
            "An allowed object cannot be read: {detail}.",
            "GRANT SELECT ON <db>.<table> TO <login>",
        ),
        CheckItem(
            "profile",
            11,
            "The user has the live settings profile enabled",
            "The user does not have the settings profile {detail} enabled (LOOM_CH_PROFILE_LIVE).",
            # `profile_result` fills in the profile's name.
            f"INHERIT '{_PROFILE}' in the user's settings profile",
        ),
        CheckItem(
            "golden",
            12,
            "Every operation's golden parameters return its declared columns",
            f"Operation {_OPERATION} did not return its declared columns with its golden "
            "parameters ({detail}).",
            "Run the operation's statement with its golden parameters as the registered user, "
            "and declare the columns and types it returns.",
        ),
    )
}


# The most connections a Postgres live source's role may hold across every Loom process.
# not a setting: the role's own limit bounds what every process's pool holds together
PG_CONNECTION_LIMIT_MAX: Final = 32

# A Postgres registration's items. The host, TLS and login items and the golden check
# keep ClickHouse's words; each other item's fix names what its result found
# (`pgcheck`), so it has none of its own.
PG_CHECK_ITEMS: Final[Mapping[str, CheckItem]] = {
    i.code: i
    for i in (
        CHECK_ITEMS["host"],
        CHECK_ITEMS["tls"],
        CHECK_ITEMS["login"],
        CheckItem(
            "pg_read_only_default",
            4,
            "The role's transactions are read-only by default",
            "The role's transactions are not read-only by default.",
        ),
        CheckItem(
            "pg_role_attributes",
            5,
            "The role has no attribute that bypasses privileges",
            "The role has an attribute that bypasses privileges.",
        ),
        CheckItem(
            "pg_listed_roles",
            6,
            "The role is a member of no role that reads or writes server files, runs "
            "programs or reads or writes all data, and can switch to no other role",
            "The role is a member of a role that reads or writes server files, runs programs "
            "or reads or writes all data, or can switch to another role.",
        ),
        CheckItem("pg_write_privileges", 7, "The role cannot write", "The role can write."),
        CheckItem(
            "pg_select_outside_objects",
            8,
            "The role can read registered tables only",
            "The role can read a table that is not registered.",
        ),
        CheckItem(
            "pg_schema_create", 9, "The role cannot create objects", "The role can create objects."
        ),
        CheckItem(
            "pg_other_hosts",
            10,
            "The role cannot open connections to other servers",
            "The role can open connections to other servers.",
        ),
        CheckItem(
            "pg_statement_timeout",
            11,
            "The role has a statement timeout at or below the live source's maximum execution time",
            "The role has no statement timeout at or below the live source's maximum execution "
            "time.",
        ),
        CheckItem(
            "pg_connection_limit",
            12,
            f"The role has a connection limit at or below {PG_CONNECTION_LIMIT_MAX}",
            f"The role has no connection limit at or below {PG_CONNECTION_LIMIT_MAX}.",
        ),
        CheckItem(
            "pg_objects",
            13,
            "Every registered table can be read",
            "A registered table is not readable.",
        ),
        replace(CHECK_ITEMS["golden"], number=14),
    )
}
# A PromQL registration's items. The host and TLS items keep ClickHouse's words, and the
# golden check its title and refusal with a fix of its own.
PROMQL_CHECK_ITEMS: Final[Mapping[str, CheckItem]] = {
    i.code: i
    for i in (
        CHECK_ITEMS["host"],
        CHECK_ITEMS["tls"],
        CheckItem("promql_login", 3, "The metrics API accepts the credential", _DETAIL),
        CheckItem(
            "promql_query_api",
            4,
            "The metrics API answers a query",
            "The metrics API did not answer a query.",
        ),
        CheckItem(
            "promql_tenant_header",
            5,
            "The tenant header, when set, has a value",
            "The tenant header has no value.",
        ),
        CheckItem(
            "promql_matchers",
            6,
            "Every enforced matcher is valid",
            "An enforced matcher is not valid.",
        ),
        CheckItem(
            "promql_caps",
            7,
            "The range, step, point and series caps are in range",
            "A cap is out of range.",
        ),
        replace(
            CHECK_ITEMS["golden"],
            number=8,
            fix="Run the operation's query with its golden parameters with the registered "
            "credential, and declare the columns of its result type.",
        ),
    )
}
# A mapped registration's items, in words of their own.
MAPPED_CHECK_ITEMS: Final[Mapping[str, CheckItem]] = {
    i.code: i
    for i in (
        CheckItem(
            "worker_configured",
            1,
            "The source worker this source names is configured",
            "The source worker this source names is not configured on this deployment.",
        ),
        CheckItem(
            "profile_approved",
            2,
            "The live profile is approved for this organization",
            "Live profile {detail} is not approved for this organization in the worker routes "
            "file.",
        ),
        CheckItem(
            "account_profile_approved",
            3,
            "The account profile is approved for live reads",
            "Operations that read as a person need an approved account profile on the source "
            "worker.",
        ),
        # Its fix is the failure's own (`MAPPED_GOLDEN_FIXES`).
        CheckItem(
            "golden",
            4,
            "Every operation's golden call answers its declared columns",
            f"Operation {_OPERATION} failed its golden call ({_DETAIL}).",
        ),
    )
}
# Each engine's items by code, which number its stored results.
ENGINE_ITEMS: Final[Mapping[str, Mapping[str, CheckItem]]] = {
    "clickhouse": CHECK_ITEMS,
    "postgres": PG_CHECK_ITEMS,
    "promql": PROMQL_CHECK_ITEMS,
    "mapped": MAPPED_CHECK_ITEMS,
}
# Every database engine's code's words: a code two engines share has ClickHouse's.
_WORDS: Final[Mapping[str, CheckItem]] = {**PROMQL_CHECK_ITEMS, **PG_CHECK_ITEMS, **CHECK_ITEMS}


def _item(r: CheckResult) -> CheckItem:
    """The words of `r`'s item: a mapped registration's own, else the same in every
    engine."""
    return MAPPED_CHECK_ITEMS[r.code] if r.engine == "mapped" else _WORDS[r.code]


# The fix of a mapped operation's failed golden call, by the code it failed with.
MAPPED_GOLDEN_FIXES: Final[Mapping[str, str]] = {
    "mapping_changed": "Mount the live profile whose mapping matches the upstream's tool or "
    "endpoint, then set and approve the spec with its operations.",
    "denied": "Check that the source worker serves this live profile to the organization and "
    "that the upstream lets the operation's credential read what it calls.",
    "reconnect": "Connect your account on the account profile again, then approve.",
    "columns_missing": "Declare the columns the operation answers, by name and in order, and "
    "set the spec again.",
    "cut_off": "Narrow the golden parameters so the answer fits the operation's byte bound, "
    "then set the spec again.",
    "upstream_error": "Approve again once the upstream answers the operation's call with its "
    "golden parameters.",
    "timeout": "Approve again once the operation's call answers in time.",
    "no_account": "Approve from your own sign-in session, with an active account on the "
    "account profile.",
    "golden_params_invalid": "Set golden parameters that the operation's parameter schema accepts.",
}


@dataclass(frozen=True, slots=True)
class CheckResult:
    # A `CheckCode`; the golden check's is "golden".
    code: str
    ok: bool
    # Fixed words only, never the target's text.
    detail: str = ""
    # The golden check: the operation that failed.
    operation: str = ""
    # What failed, at most 512 characters; never a secret or the target's text.
    subject: str = ""
    # The item's number in the checklist.
    item: int = 0
    # A fix of this result's own, over its item's: what the failure names decides it.
    fix: str = ""
    # The engine whose checklist numbers and words the item.
    engine: str = "clickhouse"


def result(code: CheckCode, ok: bool, *, engine: str = "clickhouse", **kw: Any) -> CheckResult:
    """A result of `code`, numbered and worded as its item in `engine`'s checklist."""
    return CheckResult(code, ok, item=ENGINE_ITEMS[engine][code].number, engine=engine, **kw)


def _stored(d: Mapping[str, Any], engine: str) -> CheckResult:
    """One stored result. A code `engine`'s checklist knows takes its item's number,
    whatever number it was stored under, so merged results keep item order."""
    code = str(d["code"])
    known = ENGINE_ITEMS.get(engine, {}).get(code)
    return CheckResult(
        code,
        bool(d["ok"]),
        operation=str(d.get("operation", "")),
        subject=str(d.get("subject", "")),
        item=known.number if known else int(d.get("item", 0)),
        engine=engine,
    )


def credential_unopened(engine: str) -> CheckResult:
    """The credential item of `engine`'s list, failed with no connection tried: no root
    opens the stored credential."""
    code: CheckCode = "promql_login" if engine == "promql" else "login"
    return result(code, False, engine=engine, detail=CREDENTIAL_UNOPENED)


def results_of(check_items: str, *, engine: str) -> list[CheckResult]:
    """The results a stored `check_items` value of an `engine` registration holds."""
    return [_stored(d, engine) for d in json.loads(check_items or "[]")]


def profile_result(name: str, held: bool) -> CheckResult:
    """Item 11 for the operator's live profile `name`: its refusal and fix name it, a plain
    identifier (LOOM_CH_PROFILE_LIVE's pattern)."""
    if held:
        return result("profile", True)
    fix = CHECK_ITEMS["profile"].fix.replace(_PROFILE, name)
    return result("profile", False, detail=name, fix=fix)


def merge(old: Sequence[CheckResult], new: Sequence[CheckResult]) -> list[CheckResult]:
    """`old` with each result of a code `new` holds replaced by the new one, in item
    order."""
    fresh = {r.code for r in new}
    return sorted([*(r for r in old if r.code not in fresh), *new], key=lambda r: r.item)


def merge_items(
    stored: str, new: Sequence[CheckResult], *, engine: str, login: str = ""
) -> list[dict[str, Any]]:
    """A stored `check_items` value of an `engine` registration with the item of each code
    `new` holds replaced by its new result, in item order. A kept item keeps its stored
    words, which name what it found when it ran."""
    fresh = {r.code for r in new}
    kept = [
        {**d, "item": _stored(d, engine).item}
        for d in json.loads(stored or "[]")
        if d["code"] not in fresh
    ]
    return sorted([*kept, *items_of(new, login=login)], key=lambda d: d["item"])


def judged(results: Sequence[CheckResult]) -> tuple[list[CheckResult], bool]:
    """(`results` without a login result of `LOGIN_UNJUDGED`, whether they held one). A
    run on a connection that another login opened (a Postgres check refused at the role's
    connection limit runs on a pooled one) proves nothing of a new login, and says so with
    that result, which is never stored or answered."""
    kept = [r for r in results if not (r.code == "login" and r.detail == LOGIN_UNJUDGED)]
    return kept, len(kept) < len(results)


def registration_state(results: Sequence[CheckResult], *, spec_ready: bool) -> CheckState:
    """`refused` when any result fails; `ready` when every one passes, an approved spec
    holds (`spec_ready`) and its golden check passed; `pending` otherwise."""
    if any(not r.ok for r in results):
        return "refused"
    if spec_ready and any(r.code == "golden" for r in results):
        return "ready"
    return "pending"


def _sentence(r: CheckResult) -> str:
    item = _item(r)
    if r.ok:
        return item.title
    return item.refusal.replace(_DETAIL, r.detail).replace(_OPERATION, r.operation)


def refusal_text(results: Sequence[CheckResult]) -> str:
    """One fixed sentence per failing result, in their order."""
    return " ".join(_sentence(r) for r in results if not r.ok)


def _statement(r: CheckResult, login: str) -> str:
    """A failing item's fix, its login and object filled only with a plain identifier, so
    a copied statement never holds a value that needs quoting."""
    fix = r.fix or _item(r).fix
    if r.ok or not fix:
        return ""
    if re.fullmatch(COLUMN_PATTERN, login):
        fix = fix.replace(_LOGIN, login)
    if re.fullmatch(OBJECT_PATTERN, r.subject):
        fix = fix.replace(_OBJECT, r.subject)
    return fix


def items_of(results: Sequence[CheckResult], *, login: str = "") -> list[dict[str, Any]]:
    """Each result as a reply and the stored `check_items` carry it: its number, code,
    verdict, sentence and fix."""
    return [
        {
            "item": r.item,
            "code": r.code,
            "ok": r.ok,
            "sentence": _sentence(r),
            "statement": _statement(r, login),
            "operation": r.operation,
            "subject": r.subject,
        }
        for r in results
    ]


# ---- the TLS item (2)


def plain_off_loopback(secure: bool, address: str) -> bool:
    """Whether a connection to `address` would go in plain text to an address that is not
    loopback: the rule of item 2, at the checklist and at every later connection. An IPv4
    address carried in an IPv6 one (`::ffff:a.b.c.d`) is judged as the IPv4 address the
    connection goes to: Python releases differ on the carrier's own `is_loopback`."""
    if secure:
        return False
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_loopback


# ---- the golden item

# A column name or type as a failing golden item names it, cut to this length.
_COLUMN_CHARS: Final = 128


def golden_result(
    columns: Sequence[tuple[str, str]], header: Sequence[tuple[str, str]]
) -> str | None:
    """`columns_mismatch` when a statement's header, its (name, type) pairs as the target
    reports them, differs from an operation's declared columns, in order and as exact
    strings; None when they are the same."""
    same = [tuple(c) for c in columns] == [tuple(h) for h in header]
    return None if same else "columns_mismatch"


def column_difference(columns: Sequence[tuple[str, str]], header: Sequence[tuple[str, str]]) -> str:
    """The first difference between declared `columns` and a statement's `header`, in
    words an admin copies into the spec: the type the target reports for a column, its
    name at a position, or how many columns it returns; "" when they are the same."""

    def cut(text: str) -> str:
        return text[:_COLUMN_CHARS]

    for at, ((name, declared), (reported_name, reported)) in enumerate(
        zip(columns, header, strict=False), start=1
    ):
        if name != reported_name:
            return (
                f"column {at}: the target returns {cut(reported_name)}, the spec declares "
                f"{cut(name)}"
            )
        if declared != reported:
            return (
                f"column {cut(name)}: the target reports {cut(reported)}, the spec declares "
                f"{cut(declared)}"
            )
    if len(columns) != len(header):
        return f"the target returns {len(header)} columns, the spec declares {len(columns)}"
    return ""


# ---- the read-only items (4 to 10)

# The access types a live source's user may hold: those that read and list its objects.
# A dictionary, a temporary table or a table function reads more than the allowed objects.
LIVE_READ_ACCESS: Final = frozenset(
    {"SELECT", "SHOW", "SHOW DATABASES", "SHOW TABLES", "SHOW COLUMNS"}
)
# The limits the target must pin (a value above 0 the user cannot raise): the one name of
# each single, and the first pinned name of each pair.
PINNED_LIMITS: Final = (
    ("max_execution_time",),
    ("max_memory_usage",),
    ("max_rows_to_read", "max_bytes_to_read"),
    ("max_result_rows", "max_result_bytes"),
)
# Each must be `throw`, so a statement past a limit fails instead of answering a cut result.
OVERFLOW_MODES: Final = ("result_overflow_mode", "read_overflow_mode", "timeout_overflow_mode")
# Must be 1: the target stops a statement once Loom closes its connection.
CLIENT_CLOSE_CANCELS: Final = "cancel_http_readonly_queries_on_client_close"
# The settings the engine sends on every statement: each must be one the user may change.
SENT_SETTINGS: Final = ("max_execution_time", "log_comment", "date_time_output_format")
# Sent too to a server that has it, from this (major, minor) release on.
_ADMISSION: Final = "workload_admission_timeout_ms"
_ADMISSION_SINCE: Final = (26, 9)
# What the server answers a statement that sets a setting the user may not change:
# READONLY and SETTING_CONSTRAINT_VIOLATION.
REFUSED_CODES: Final = frozenset({164, 452})
# ACCESS_DENIED: a user that cannot read system.processes reads no other user's statement.
ACCESS_DENIED: Final = 497
# The plan step ClickHouse adds only when a row policy applies to the reading user.
_ROW_POLICY_STEP = "Filter (Row-level security filter)"
# The names a trial statement may set, each from the constants above.
_TRIAL_NAMES: Final = frozenset(
    {"readonly", *(n for group in PINNED_LIMITS for n in group), *OVERFLOW_MODES}
)
# Item 7's three refusals, and the fix of each.
_HOLDS_MORE = "The user holds more than read access ({names})."
_ROLES_OFF = "The user holds roles that are not default roles ({names})."
_PROCESSES_OPEN = (
    "The user can read other users' statements in system.processes; give it a row policy."
)
# Item 7 when the grants, or the plan that shows a row policy on system.processes, could
# not be read.
GRANTS_UNREAD: Final = "The user's grants could not be read."
_REVOKE = "REVOKE <grant> ON <scope> FROM <login>"
_DEFAULT_ROLES = "SET DEFAULT ROLE ALL TO <login>"
_OWN_QUERIES = (
    "CREATE ROW POLICY loom_own_queries ON system.processes USING user = currentUser() TO <login>"
)
# The names a detail lists before it counts the rest, each cut to this length.
_DETAIL_NAMES = 4
_NAME_CHARS = 128


def sent_settings_for(server_version: str) -> tuple[str, ...]:
    """The settings the engine sends to a server of `server_version`: the admission wait
    only from the release that has it."""
    major, _, rest = server_version.partition(".")
    try:
        release = (int(major), int(rest.partition(".")[0]))
    except ValueError:
        return SENT_SETTINGS
    return (*SENT_SETTINGS, _ADMISSION) if release >= _ADMISSION_SINCE else SENT_SETTINGS


def settings_read(server_version: str) -> list[str]:
    """The settings items 6 and 9 read: every pinned limit, the overflow modes, the sent
    settings and the client-close switch, each once."""
    names = (
        *(n for group in PINNED_LIMITS for n in group),
        *OVERFLOW_MODES,
        *sent_settings_for(server_version),
        CLIENT_CLOSE_CANCELS,
    )
    return list(dict.fromkeys(names))


def trial(name: str, value: int | Literal["break"]) -> str:
    """A statement the server must refuse: it sets `name`, one of the constant names here,
    to an integer Loom computes or to 'break', in its text, so the server judges it and
    neither a caller's input nor the client library's setting checks enter it."""
    if name not in _TRIAL_NAMES:
        raise ValueError(f"{name} is not a setting a trial sets")
    literal = "'break'" if value == "break" else str(int(value))
    return f"SELECT 1 SETTINGS {name} = {literal}"


# Item 9's values beside `max_execution_time`: constants, as every statement sends them.
_SENT_VALUES: Final = {
    "log_comment": "'loom live check'",
    "date_time_output_format": "'iso'",
    _ADMISSION: "1000",
}


def sent_statement(server_version: str, max_execution_s: int) -> str:
    """Item 9's statement: each setting the engine sends, at the value it sends, in its
    text."""
    values = {"max_execution_time": str(int(max_execution_s)), **_SENT_VALUES}
    sent = ", ".join(f"{n} = {values[n]}" for n in sent_settings_for(server_version))
    return f"SELECT 1 SETTINGS {sent}"


def raised(value: str) -> int:
    """A pinned value raised tenfold, as the integer a trial sets: always above it."""
    return max(1, math.ceil(float(value) * 10))


def processes_limited(plan: Sequence[str]) -> bool:
    """Whether the plan of a count over system.processes filters by a row policy: the step
    ClickHouse adds only when one applies to the user, under the plan's tree drawing."""
    return any(line.lstrip(" \t│├└─").startswith(_ROW_POLICY_STEP) for line in plan)


def name_list(items: Sequence[str]) -> str:
    """At most four names, each cut, then how many more: a detail's list."""
    shown = ", ".join(n[:_NAME_CHARS] for n in items[:_DETAIL_NAMES])
    rest = len(items) - _DETAIL_NAMES
    return f"{shown} and {rest} more" if rest > 0 else shown


def grants_result(
    holds_more: Sequence[str], roles_off: Sequence[str], *, processes_open: bool
) -> CheckResult:
    """Item 7 from what the grants review found and the processes check: one sentence and
    one fix for each kind of failure, in that order."""
    found = [
        (_HOLDS_MORE.format(names=name_list(holds_more)), _REVOKE) if holds_more else None,
        (_ROLES_OFF.format(names=name_list(roles_off)), _DEFAULT_ROLES) if roles_off else None,
        (_PROCESSES_OPEN, _OWN_QUERIES) if processes_open else None,
    ]
    failed = [f for f in found if f is not None]
    if not failed:
        return result("grants", True)
    return result(
        "grants",
        False,
        detail=" ".join(sentence for sentence, _ in failed),
        fix="; ".join(fix for _, fix in failed),
    )


# The bounds of the stored objects' description: a comment's characters, an object's
# columns, and the whole JSON, which drops columns from the largest objects first.
# not a setting: the stored column and the schema cards that read it are sized for it
COMMENT_CHARS: Final = 1_000
# not a setting: the stored column and the schema cards that read it are sized for it
_COLUMNS_MAX: Final = 1_000
# not a setting: the stored column and the schema cards that read it are sized for it
_OBJECTS_BYTES: Final = 2 * 1024 * 1024


def _key(column: Mapping[str, Any]) -> str:
    if flag(column.get("is_in_primary_key")):
        return "primary"
    return "sorting" if flag(column.get("is_in_sorting_key")) else ""


def flag(value: Any) -> bool:
    """A ClickHouse flag as JSON answers it: a number, a quoted number or a boolean."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false")
    return bool(value)


def _rows(value: Any) -> int | None:
    return None if value is None else int(value)


def describe_objects(
    objects: Sequence[str],
    tables: Sequence[Mapping[str, Any]],
    columns: Sequence[Mapping[str, Any]],
    *,
    attested: Sequence[str] = (),
    columns_cut: bool = False,
) -> str:
    """The stored description of the allowed objects (`objects_json`), from the rows of
    `system.tables` and `system.columns`: per object its engine, comment, keys, its row
    count only when attested (a row policy may restrict it otherwise) and its columns.
    `columns_cut`: the columns read stopped at its limit, so the last object it reached and
    every object it did not reach are marked `columns_capped`."""
    by_table = {f"{t['database']}.{t['name']}": t for t in tables}
    by_object: dict[str, list[Mapping[str, Any]]] = {}
    for c in columns:
        by_object.setdefault(f"{c['database']}.{c['table']}", []).append(c)
    reached = next(reversed(by_object), None) if columns_cut else None
    out: list[dict[str, JsonValue]] = []
    for obj in objects:
        table = by_table.get(obj, {})
        cols = by_object.get(obj, [])
        capped = len(cols) > _COLUMNS_MAX or (columns_cut and (obj == reached or not cols))
        out.append(
            {
                "object": obj,
                "engine": str(table.get("engine", "")),
                "comment": str(table.get("comment", ""))[:COMMENT_CHARS],
                "sorting_key": str(table.get("sorting_key", "")),
                "primary_key": str(table.get("primary_key", "")),
                "partition_key": str(table.get("partition_key", "")),
                "total_rows": _rows(table.get("total_rows")) if obj in attested else None,
                "columns": [
                    {
                        "name": str(c["name"]),
                        "type": str(c["type"]),
                        "comment": str(c.get("comment", ""))[:COMMENT_CHARS],
                        "key": _key(c),
                    }
                    for c in cols[:_COLUMNS_MAX]
                ],
                "columns_capped": capped,
            }
        )
    return _bounded_objects(out)


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


def _bounded_objects(objects: list[dict[str, JsonValue]]) -> str:
    """`objects` as JSON within `_OBJECTS_BYTES`: the largest object's columns are halved
    until the whole fits, each object cut marked `columns_capped`."""
    sizes = [_size(o) for o in objects]
    total = sum(sizes) + max(0, len(objects) - 1) * 2 + 2  # ", " between, "[]" around
    while total > _OBJECTS_BYTES:
        with_columns = [i for i, o in enumerate(objects) if o["columns"]]
        if not with_columns:
            break  # nothing left to drop: the comments and keys alone pass the bound
        i = max(with_columns, key=sizes.__getitem__)
        cols = cast(list[JsonValue], objects[i]["columns"])
        objects[i] = {**objects[i], "columns": cols[: len(cols) // 2], "columns_capped": True}
        size = _size(objects[i])
        total += size - sizes[i]
        sizes[i] = size
    return json.dumps(objects, ensure_ascii=False)
