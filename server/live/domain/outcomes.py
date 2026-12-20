"""What a live leg's final state means: for its breaker, its metric and the stable words
`knowledge.search` names a live source's outcome with.

One rule (`breaker_verdict`) judges every outcome, returned by a runner or raised: an
upstream that failed or ran out of time counts against the registration's breaker, an
answer counts for it, and an answer the upstream gave this one request (a limit, an
unknown identifier, a denied object) or a leg that never reached the upstream says
nothing of its health, so it frees the probe.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Literal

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
UNKNOWN_DATABASE: Final = 81
TOO_MANY_ROWS: Final = 158  # not a setting: ClickHouse's error code
TIMEOUT_EXCEEDED: Final = 159  # not a setting: ClickHouse's error code
READONLY: Final = 164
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
