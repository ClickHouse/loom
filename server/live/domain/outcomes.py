"""What a live leg's final state means: for its breaker, its metric and the stable words
`knowledge.search` names a live source's outcome with.

One rule (`breaker_verdict`) judges every outcome, returned by a runner or raised: an
upstream that failed or ran out of time counts against the registration's breaker, an
answer counts for it, and an answer the upstream gave this one request (a limit, an
unknown identifier, a denied object) or a leg that never reached the upstream says
nothing of its health, so it frees the probe.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, Literal

from server.core.read_envelope import LEG_REASONS

# A leg's (state, reason) as `knowledge.search` names a live source's outcome: its
# `LiveSourceOutcome` vocabulary is stable, so a new leg state maps onto its words.
KNOWLEDGE_OUTCOME: Final[Mapping[tuple[str, str | None], tuple[str, str]]] = {
    ("searched", None): ("searched", ""),
    ("partial", "hits"): ("searched", "hits"),
    ("cut_off", "deadline"): ("cut_off", "time"),
    ("cut_off", "hits"): ("cut_off", "hits"),
    ("skipped", "budget"): ("skipped", "limit"),
    ("skipped", "source_limit"): ("skipped", "limit"),
    ("skipped", "owner"): ("skipped", "owner"),
    ("skipped", "kind"): ("skipped", "kind"),
    ("skipped", "not_configured"): ("skipped", "inactive"),
    ("unavailable", "breaker_open"): ("unavailable", ""),
    ("rate_limited", None): ("rate_limited", ""),
    ("unavailable", None): ("unavailable", ""),
    ("unavailable", "upstream_error"): ("unavailable", ""),
    ("unavailable", "reach_unverified"): ("unavailable", ""),
    ("not_found", None): ("not_found", ""),
}

# Upstream error classes that say the upstream is unhealthy; "" is an unclassified error
# (a native client's, a transient network failure).
_BREAKER_CLASSES: Final = frozenset({"", "timeout", "other"})
# The bounds an engine stops a leg at itself, which end an answer, not an outage.
_OWN_BOUNDS: Final = frozenset({"bytes", "hits", "series"})

# The statuses of a `live.query` call that answered, whose rows an answer may cite;
# every other is a refusal of the call.
ANSWERED: Final = ("ok", "partial")

# The fixed reasons a live call is refused with.
REFUSAL_REASONS: Final = frozenset(
    {
        "unknown_operation",
        "param_invalid",
        "required_filter_missing",
        "estimate_over_budget",
        "sql_disabled",
        "sql_refused",
        "upstream_error",
        "mapping_changed",
        "reply_budget_too_small",
        "registration_refused",
    }
)


# What a target's error says, in fixed words: the class a refusal names, never the
# target's text. `columns_mismatch` is no error code: a statement whose header differs from
# its operation's declared columns (`checks.golden_result`).
UpstreamClass = Literal[
    "unknown_identifier", "access_denied", "timeout", "limit", "columns_mismatch", "other"
]

# ClickHouse's error codes, by their names there. Domain code reads no `server.core.ch*`
# module (the package contract), so the ones `server.core.ch_errors` names as `*_CODE`
# are named here again, and a unit test holds the two equal.
NO_SUCH_COLUMN_IN_TABLE: Final = 16
UNKNOWN_FUNCTION: Final = 46
UNKNOWN_IDENTIFIER: Final = 47
UNKNOWN_TABLE: Final = 60
SYNTAX_ERROR: Final = 62
UNKNOWN_DATABASE: Final = 81
TOO_MANY_ROWS: Final = 158  # not a setting: ClickHouse's error code
TIMEOUT_EXCEEDED: Final = 159  # not a setting: ClickHouse's error code
READONLY: Final = 164
TOO_DEEP_AST: Final = 167
TOO_BIG_AST: Final = 168
QUOTA_EXCEEDED: Final = 201
TOO_MANY_SIMULTANEOUS_QUERIES: Final = 202
SOCKET_TIMEOUT: Final = 209  # not a setting: ClickHouse's error code
MEMORY_LIMIT_EXCEEDED: Final = 241  # not a setting: ClickHouse's error code
TOO_MANY_BYTES: Final = 307
QUERY_WAS_CANCELLED: Final = 394
TOO_MANY_ROWS_OR_BYTES: Final = 396
SETTING_CONSTRAINT_VIOLATION: Final = 452
ACCESS_DENIED: Final = 497
AUTHENTICATION_FAILED: Final = 516
NOTHING_TO_KILL: Final = 785  # not a setting: ClickHouse's error code

_CLASS_BY_CODE: Final[Mapping[int, UpstreamClass]] = {
    **dict.fromkeys(
        (
            NO_SUCH_COLUMN_IN_TABLE,
            UNKNOWN_FUNCTION,
            UNKNOWN_IDENTIFIER,
            UNKNOWN_TABLE,
            UNKNOWN_DATABASE,
        ),
        "unknown_identifier",
    ),
    **dict.fromkeys(
        (READONLY, SETTING_CONSTRAINT_VIOLATION, ACCESS_DENIED, AUTHENTICATION_FAILED),
        "access_denied",
    ),
    **dict.fromkeys((TIMEOUT_EXCEEDED, SOCKET_TIMEOUT, QUERY_WAS_CANCELLED), "timeout"),
    **dict.fromkeys(
        (
            TOO_MANY_ROWS,
            QUOTA_EXCEEDED,
            TOO_MANY_SIMULTANEOUS_QUERIES,
            MEMORY_LIMIT_EXCEEDED,
            TOO_MANY_BYTES,
            TOO_MANY_ROWS_OR_BYTES,
        ),
        "limit",
    ),
}


def upstream_class(code: int | None) -> UpstreamClass:
    """The class of a target's error code; `other` for any code not named, or none."""
    return _CLASS_BY_CODE.get(code, "other") if code is not None else "other"


def knowledge_outcome(state: str, reason: str | None) -> tuple[str, str]:
    """The `(status, reason)` `knowledge.search` names a leg's outcome with;
    `("unavailable", "")` for a state it has no words for."""
    return KNOWLEDGE_OUTCOME.get((state, reason), ("unavailable", ""))


def breaker_verdict(state: str, reason: str | None, cls: str = "") -> Literal["fail", "ok", "none"]:
    """`fail` for an upstream that failed (an `upstream_error` of class "", `timeout` or
    `other`) or a leg cut at its deadline; `ok` for an answer, one an engine stopped at
    its own bound included; `none`, which frees the probe, for every other outcome: a
    refusal, a skip, not found, rate limited, any other unavailable reason and an
    `upstream_error` the upstream gave this one request (`unknown_identifier`,
    `access_denied`, `limit`, `columns_mismatch`)."""
    if state == "unavailable" and reason == "upstream_error":
        return "fail" if cls in _BREAKER_CLASSES else "none"
    if state == "cut_off" and reason == "deadline":
        return "fail"
    if state in ("searched", "partial") or (state == "cut_off" and reason in _OWN_BOUNDS):
        return "ok"
    return "none"


def metric_reason(reason: str | None) -> str:
    """The leg counter's `reason` attribute, from a closed set: the reason when it is a
    leg reason or a refusal reason, "" for none and "other" for anything else."""
    if reason is None:
        return ""
    return reason if reason in LEG_REASONS or reason in REFUSAL_REASONS else "other"


# ---- the fixed sentences of a live call's refusals: each names the live source by its
# registered name and never holds upstream text, so a person reads `rewrite.text` and an
# agent the keys beside it.

REACH_UNVERIFIED: Final = "Loom could not verify your access to this live source right now; retry."
BREAKER_OPEN: Final = (
    "Live source {name} is paused after repeated upstream failures; "
    "retry after {retry_after_s:.0f} s."
)
REGISTRATION_REFUSED: Final = (
    "Live source {name} is not serving: its checks did not pass, are out of date, or its "
    "spec is not approved. A namespace admin sees why in the Live tab under Library → "
    "Sources."
)
TIER_MISMATCH: Final = (
    "Live source {name} is not serving: its environment tier does not match this "
    "deployment's. A namespace admin sets its tier, or records an override reason, in the "
    "Live tab under Library → Sources."
)
CREDENTIAL_UNREADABLE: Final = (
    "Live source {name} is not serving: its stored key could not be read. A namespace "
    "admin removes the source and adds it again, which makes a new key, then pins its new "
    "public key and its new audience upstream."
)
TIME_FORMATS: Final = (
    "Times are now, now-1h (s, m, h, d or w) or an ISO 8601 time with Z or an offset."
)
# The same for an address that names nothing and one in a namespace the caller cannot read.
UNKNOWN_OPERATION: Final = "No operation {op} that you can read."
# The suggested addresses, in rank order.
CLOSE_MATCHES: Final = " Close matches: {ops}."
# Suggestions come from the first registrations by namespace and name; the rest are counted.
NOT_SEARCHED: Final = " {n} more live sources you can read were not searched for close matches."
# The same for a handle that names nothing and one another caller stored.
HANDLE_NOT_FOUND: Final = (
    "This result handle is unknown or belongs to another caller; run the live.query call "
    "that made it again."
)
HANDLE_EXPIRED: Final = (
    "This result handle expired at {expired_at}; run the live.query call that made it again."
)
REPLY_BUDGET_TOO_SMALL: Final = (
    "The first row of this call needs {min_reply_chars} characters, more than the reply "
    "budget allows ({bound_by}). Ask for fewer fields, or a larger reply_chars when the "
    "bound is the call's."
)
# What a refusal of a number or boolean sent as a string adds.
JSON_VALUE_HINT: Final = " Send it as a JSON number or boolean, not as a string."
# The longest parameter name and identifier a sentence repeats.
_NAME_CHARS: Final = 64
_IDENTIFIER_CHARS: Final = 128


def upstream_error_text(name: str, cls: str, identifier: str | None) -> str:
    """The sentence of an `upstream_error`: its class, and the identifier it concerns when
    that matched one the live source declares (never the target's text)."""
    on = f" on {identifier[:_IDENTIFIER_CHARS]}" if identifier else ""
    return f"Live source {name} answered an error: {cls}{on}."


def _number(value: float) -> str:
    """A bound as a caller sends it: a whole one without a fraction or an exponent, any
    other in full."""
    return str(int(value)) if float(value).is_integer() else str(value)


def _range(schema: Mapping[str, Any]) -> str:
    low, high = schema.get("min"), schema.get("max")
    if low is not None and high is not None:
        return f" from {_number(low)} to {_number(high)}"
    if low is not None:
        return f" of at least {_number(low)}"
    if high is not None:
        return f" of at most {_number(high)}"
    return ""


def _strings(schema: Mapping[str, Any], each: str = "") -> str:
    out = f" of at most {schema['max_length']} characters{each}" if schema.get("max_length") else ""
    if schema.get("pattern"):
        out += f" matching {schema['pattern']}"
    return out


def kind_text(schema: Mapping[str, Any]) -> str:
    """What a parameter takes, in words, from its declaration (`spec.schema_of`)."""
    match schema["type"]:
        case "string":
            return f"a string{_strings(schema)}"
        case "int":
            return f"an integer{_range(schema)}"
        case "float":
            return f"a number{_range(schema)}"
        case "bool":
            return "true or false"
        case "datetime":
            return "a time"
        case "duration":
            return f"a duration in seconds or as <n>s, m, h or d{_range(schema)}"
        case "enum":
            return f"one of {', '.join(schema['values'])}"
        case "array_string":
            return f"a list of strings{_strings(schema, ' each')}"
        case "array_int":
            return "a list of integers"
    return str(schema["type"])


def param_invalid_text(
    param: str, schema: Mapping[str, Any] | None, value: Any, names: Sequence[str]
) -> str:
    """The sentence of a `param_invalid` refusal of `param`: a name the operation does
    not declare (`schema` None, naming the ones it takes from `names`), a required one
    left out (`value` None), or a value that does not fit. A time adds the formats it
    takes, and a number or boolean sent as a string says to send a JSON value."""
    shown = param[:_NAME_CHARS]
    if schema is None:
        takes = ", ".join(names) if names else "no parameters"
        return f"{shown} is not a parameter of this operation; it takes {takes}."
    kind = kind_text(schema)
    if value is None:
        text = f"Parameter {shown} is required; it takes {kind}."
    else:
        text = f"Parameter {shown} takes {kind}; the value sent does not fit."
    if schema["type"] == "datetime":
        text += f" {TIME_FORMATS}"
    elif schema["type"] in ("int", "float", "bool") and isinstance(value, str):
        text += JSON_VALUE_HINT
    return text


_SPAN_UNITS: Final = (("d", 86_400), ("h", 3_600), ("min", 60))


def human_span(seconds: float) -> str:
    """A span written exactly, as a whole number of at least two days, hours or minutes,
    the largest unit that fits, else of seconds ("7 d", "24 h", "90 min", "45 s")."""
    n = math.ceil(seconds)
    unit, size = next(((u, s) for u, s in _SPAN_UNITS if n >= 2 * s and n % s == 0), ("s", 1))
    return f"{n // size} {unit}"


def rough_span(seconds: float, *, down: bool = False) -> str:
    """A span rounded to the largest of days, hours and minutes it holds at least two of,
    else to seconds, with "about" when rounding changed it ("25 h", "about 21 d"); with
    `down`, rounded down and never "about", for a bound a sentence offers: "at most 45 h"
    of 45 h 49 min 45 s holds whatever it admits."""
    unit, size = next(((u, s) for u, s in _SPAN_UNITS if seconds >= 2 * s), ("s", 1))
    n = math.floor(seconds / size) if down else round(seconds / size)
    return f"{n} {unit}" if down or n * size == seconds else f"about {n} {unit}"


def range_text(param: str, pair: str, max_range_s: float, requested_s: float | None) -> str:
    """The sentence of a `required_filter_missing` refusal: a time range whose start was
    left out (`requested_s` None), or one wider than the operation reads at once. The
    limit reads exactly; the span asked, which runs to now when its end is left out,
    reads rounded."""
    start, end, widest = param[:_NAME_CHARS], pair[:_NAME_CHARS], human_span(max_range_s)
    if requested_s is None:
        return (
            f"{start} is required: this operation reads at most {widest} at a time. "
            f"Send {start} and {end}."
        )
    return (
        f"The range from {start} to {end} spans {rough_span(requested_s)}, wider than this "
        f"operation's limit of {widest}. Narrow it and call again."
    )


def _names(params: Sequence[str]) -> str:
    """Parameter names as a sentence lists them: "a", "a and b", "a, b and c"."""
    if not params:
        return "the call's filters"
    shown = [p[:_NAME_CHARS] for p in params]
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} and {shown[-1]}"


def estimate_text(
    rows: int | None, ceiling: int, params: Sequence[str], *, of: str = "this operation"
) -> str:
    """The sentence of an `estimate_over_budget` refusal, naming the parameters that narrow
    the call and whose ceiling it is (`of`); `rows` None when the counts are withheld, so
    the sentence names none."""
    narrow = _names(params)
    if rows is None:
        return (
            f"This call would read more rows than {of}'s ceiling of {ceiling:,}. "
            f"Narrow {narrow} and call again."
        )
    return (
        f"This call would read about {rows:,} rows, over {of}'s ceiling of "
        f"{ceiling:,}. Narrow {narrow} and call again."
    )


# The hint of an answered call that read no rows over a time window.
EMPTY_WINDOW: Final = "No rows in this window; check the filters or widen the time range."


def field_invalid_text(field: str, columns: Sequence[str]) -> str:
    """The sentence of a `param_invalid` refusal of `fields`: a name that is no column of
    the operation, and the columns it answers."""
    return (
        f"{field[:_NAME_CHARS]} is not a column of this operation; it answers {', '.join(columns)}."
    )


# ---- the sentences of a refused reduction: what to change in the plan, each name cut to
# `_NAME_CHARS`; the result's full column names are in the refusal beside it.

REDUCE_NOTHING: Final = "Send group_by, aggregates or both."
REDUCE_UNSTORED: Final = (
    "Loom could not store this result to reduce it right now; retry after {retry_after_s} s."
)
REDUCE_ROUTED: Final = "A {name} operation does not reduce its rows; drop reduce."


def reduce_unknown_text(name: str, columns: Sequence[str]) -> str:
    listed = ", ".join(c[:_NAME_CHARS] for c in columns)
    return f"{name[:_NAME_CHARS]} is not a column of this result. Its columns: {listed}."


def reduce_needs_column_text(fn: str) -> str:
    return f"{fn} needs a column."


def reduce_not_served_text(fn: str, column: str, column_type: str, served: Sequence[str]) -> str:
    """The sentence of `fn` over a column whose type serves only the functions `served`."""
    listed = ", ".join(served[:-1]) + " and " + served[-1]
    return f"{fn} is not served over {column[:_NAME_CHARS]} ({column_type}); {listed} are."


def reduce_twice_text(name: str) -> str:
    return f"{name[:_NAME_CHARS]} appears twice in the reduced result; drop one of them."


def reduce_order_text(name: str) -> str:
    return f"order names {name[:_NAME_CHARS]}, which is not a group_by column or an aggregate."


def reduce_whole_text(field: str) -> str:
    """The sentence of a reduce call that also sends `field`, which bounds its rows."""
    return f"reduce works on the whole result; drop {field}."


# ---- ad hoc SQL: why a statement was refused, and the sentence that says so

# The rule an ad hoc statement broke: one the statement's text shows (the first seven and
# `syntax`, and a table function, by-name lookup, connection detail, subquery or Postgres
# name the text holds), or one the target's plan of it shows.
GuardRule = Literal[
    "multiple_statements",
    "leading_keyword",
    "pg_leading_keyword",
    "show_target",
    "settings_clause",
    "format_clause",
    "parameter",
    "syntax",
    "table_function",
    "by_name_lookup",
    "connection_detail",
    "subquery",
    "pg_refused_name",
    "table_not_allowed",
    "table_not_attested",
    "required_filter",
    "unparsed",
    "too_complex",
    "unknown_identifier",
    "access_denied",
]

GUARD_SENTENCES: Final[Mapping[GuardRule, str]] = {
    "multiple_statements": (
        "Send one statement per call; this text holds more than one. Split it into separate calls."
    ),
    "leading_keyword": (
        "Ad hoc SQL runs SELECT, WITH … SELECT, DESCRIBE, SHOW TABLES, SHOW DATABASES, SHOW "
        "COLUMNS, SHOW CREATE and EXPLAIN ESTIMATE only. This statement starts with {subject}."
    ),
    "pg_leading_keyword": (
        "Ad hoc SQL on a Postgres source runs SELECT, WITH, VALUES and TABLE only. This "
        "statement starts with {subject}."
    ),
    "show_target": (
        "DESCRIBE, SHOW COLUMNS and SHOW CREATE TABLE take one allowed table name here."
    ),
    "settings_clause": (
        "Remove the SETTINGS clause: Loom sets the statement's settings. Quote an identifier "
        "named settings."
    ),
    "format_clause": (
        "Remove the FORMAT clause: choose the reply format with the call's format field."
    ),
    "parameter": (
        "Ad hoc SQL takes no parameters; write the value in the statement, or use a named "
        "operation."
    ),
    "syntax": (
        "The statement could not be read: {subject} at character {pos}. Fix it and call again."
    ),
    "table_function": (
        "Table functions are not run here; {subject}(…) was found. Use one of the operations "
        "below, or query an allowed table."
    ),
    "by_name_lookup": (
        "{subject} looks up a table, dictionary or setting by name and is not run here. Join "
        "the allowed table instead."
    ),
    "connection_detail": (
        "{subject} answers this live source's login, host or port, which only its admins "
        "see, and is not run here. Leave it out of the statement."
    ),
    "subquery": (
        "A scalar or EXISTS subquery, or an EXPLAIN in brackets, runs while the source plans "
        "the statement, before its plan is checked, so it is not sent. Put a subquery right "
        "after FROM, JOIN or IN, or name it in WITH name AS (…)."
    ),
    "pg_refused_name": (
        "{subject} is not run on a Postgres source: it shows or ends sessions of the "
        "source's role, which other callers share, or runs a query written in a string. "
        "Query an allowed table instead."
    ),
    "table_not_allowed": "{subject} is not one of this live source's tables. Allowed: {allowed}.",
    "table_not_attested": (
        "EXPLAIN ESTIMATE is answered only for tables an admin attested; {subject} is not. "
        "Send the query itself with estimate_only instead."
    ),
    "required_filter": (
        "Reads of {subject} must filter on {column} in WHERE, PREWHERE or the join condition "
        "of the query that reads it. Add a condition on {column} and call again."
    ),
    "unparsed": "The statement's plan could not be checked. Simplify it and call again.",
    "too_complex": "The statement's plan is too large to check. Split it into smaller statements.",
    "unknown_identifier": (
        "{subject} is not known to the source. The schema of the allowed tables is below."
    ),
    "access_denied": (
        "The source's user may not read what this statement reads. The allowed tables are below."
    ),
}
SQL_DISABLED: Final = (
    "This live source runs named operations only; ad hoc SQL is off. Use one of the "
    "operations below."
)
PROMQL_DISABLED: Final = (
    "This live source runs named operations only; ad hoc PromQL is off. Use one of the "
    "operations below."
)
# Added to an SQL refusal whose operations the caller's audience leaves none of.
NO_OPERATION_OPEN: Final = " No named operation of this live source is open to you."
# The subject of an `unknown_identifier` refusal whose name the source does not declare.
UNDECLARED_NAME: Final = "A name in the statement"
# The rule a target's error code names for an ad hoc statement's plan (`guard_rule`).
GUARD_RULE_BY_CODE: Final[Mapping[int, GuardRule]] = {
    **dict.fromkeys((TOO_MANY_ROWS_OR_BYTES, TOO_DEEP_AST, TOO_BIG_AST), "too_complex"),
    **dict.fromkeys(
        (
            NO_SUCH_COLUMN_IN_TABLE,
            UNKNOWN_FUNCTION,
            UNKNOWN_IDENTIFIER,
            UNKNOWN_TABLE,
            UNKNOWN_DATABASE,
        ),
        "unknown_identifier",
    ),
    ACCESS_DENIED: "access_denied",
    SYNTAX_ERROR: "syntax",
}
# The tables a `table_not_allowed` sentence lists, at most.
_ALLOWED_SHOWN: Final = 10
# The statement's own text a sentence repeats, at most.
_SUBJECT_CHARS: Final = 128


def guard_rule(code: int | None) -> GuardRule | None:
    """The rule a target's error with `code` refuses an ad hoc statement's plan with: the
    code's own (`GUARD_RULE_BY_CODE`), or `unparsed` for a code of no upstream class, the
    statement's own error. None for no code, or for a limit, a denial or a timeout, which
    the leg answers as its `upstream_error`."""
    if code is None:
        return None
    if (rule := GUARD_RULE_BY_CODE.get(code)) is not None:
        return rule
    return None if code in _CLASS_BY_CODE else "unparsed"


def guard_text(
    rule: GuardRule,
    *,
    subject: str = "",
    pos: int = 0,
    column: str = "",
    allowed: Sequence[str] = (),
) -> str:
    """The sentence of an SQL refusal for `rule`: `subject` is the name it concerns, `pos`
    a `syntax` refusal's character, `column` a required filter's and `allowed` the live
    source's tables, ten at most, then how many more."""
    shown = ", ".join(allowed[:_ALLOWED_SHOWN]) or "none"
    if len(allowed) > _ALLOWED_SHOWN:
        shown += f" and {len(allowed) - _ALLOWED_SHOWN} more"
    return GUARD_SENTENCES[rule].format(
        subject=subject[:_SUBJECT_CHARS],
        pos=pos,
        column=column[:_NAME_CHARS],
        allowed=shown,
    )


def adhoc_field_text(field: str) -> str:
    """The sentence of a `param_invalid` refusal of an ad hoc call that sent `params`,
    `fields` or `reduce`."""
    write = "the grouping" if field == "reduce" else "the values and columns"
    return f"Ad hoc SQL takes no {field}: write {write} in the statement, or use a named operation."


# ---- the sentences of a PromQL call's refusals

# Text in which the live source's enforced matchers cannot be placed, and text too long
# once they are, by the rule a refusal names.
PROMQL_UNREADABLE: Final[Mapping[str, str]] = {
    "unreadable": "The query could not be read to add the live source's matchers.",
    "too_long": (
        "The query is too long once the live source's matchers are added to each "
        "selector; name fewer selectors."
    ),
}


def seconds_text(seconds: float, *, grouped: bool = True) -> str:
    """Seconds as a sentence writes them: never in exponent form, with no fraction when
    whole, thousands separated when `grouped`, and to the millisecond a request sends,
    or in full under a millisecond, which that would print as 0."""
    if 0 < seconds < 0.001:
        return format(Decimal(repr(seconds)), "f")
    return f"{seconds:{',' if grouped else ''}.3f}".rstrip("0").rstrip(".")


def points_text(
    range_s: float, step_s: float, points: int, cap: int, min_step_s: float, max_range_s: float
) -> str:
    """The sentence of a PromQL call refused for its points per series: the points the
    range and step make, the cap, and the smallest step and the widest range it allows,
    the step a whole count rounded up and the range rounded down, so either fix fits."""
    return (
        f"{rough_span(range_s)} at {seconds_text(step_s)} s is {points:,} points per series; "
        f"the cap is {cap:,}. Use a step of at least {math.ceil(min_step_s):,} s, or a range "
        f"of at most {rough_span(max_range_s, down=True)}."
    )


def query_range_text(range_s: float, max_range_s: float) -> str:
    """The sentence of a PromQL call whose query reads a range wider than the live source
    allows."""
    return (
        f"A range in the query spans {rough_span(range_s)}, wider than this live source's "
        f"limit of {human_span(max_range_s)}. Narrow it and call again."
    )


def resolution_text(resolution_s: float, min_step_s: float) -> str:
    """The sentence of a PromQL call whose subquery steps finer than the live source
    allows."""
    return (
        f"A subquery in the query steps every {seconds_text(resolution_s)} s, finer than this "
        f"live source's finest step of {seconds_text(min_step_s)} s. Use a coarser resolution."
    )


def promql_field_text(field: str) -> str:
    """The sentence of a `param_invalid` refusal of an ad hoc PromQL call that sent
    `fields` or `reduce`."""
    return (
        f"Ad hoc PromQL takes no {field}: its result has fixed columns; use a named "
        "operation to reduce it."
    )


def engine_text(field: str, engine: str, takes: str) -> str:
    """The sentence of a `param_invalid` refusal of ad hoc text for another engine, such
    as SQL sent to a PromQL source: `field` the call sent, `takes` the one the engine
    reads."""
    return f"This live source is a {engine} source and takes no {field}; send {takes}."
