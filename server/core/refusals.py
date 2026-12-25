"""The refusal reasons a client acts on, one row each: the code and status the error
class that raises it answers, whether resending can pass, the one sentence that says what
to do next, and the SDK class it raises where it has one of its own.

A reason is matched with its code (`next_step_for`): a reason raised under another code is
another refusal. Every coded error body passes through `errors.classified`, which fills
`next_step` from the row when the body sets none, so a raise site whose step depends on
the call keeps its own. The SDKs map each row through generated tables
(`scripts/codegen/sdk_*_gen.py`), and `docs/reference/errors.md` lists them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

# The SDK class a row raises; '' maps through the code to the class the SDK already has.
SdkClass = Literal["", "DelegationRequired", "LabelRefused"]
SDK_CLASSES: Final[tuple[SdkClass, ...]] = ("DelegationRequired", "LabelRefused")
# The code each SDK class extends, so a reason raises a subclass of its code's class.
SDK_CLASS_CODES: Final[Mapping[str, str]] = {
    "DelegationRequired": "AUTH_INVALID",
    "LabelRefused": "VALIDATION_FAILED",
}
# The step of a retryable row: `{n}` is the body's `retry_after_s`.
RETRY_AFTER: Final = "Retry after {n} seconds."
RETRY_SHORTLY: Final = "Retry shortly."


@dataclass(frozen=True)
class Refusal:
    reason: str
    status: int
    code: str
    retryable: bool
    # What the caller does next, one sentence; '' for a fault in the caller's
    # configuration that no call of theirs repairs.
    next_step: str
    sdk_class: SdkClass = ""
    # The detail keys every body of this reason holds.
    carries: tuple[str, ...] = ()


def _rows(
    reasons: tuple[str, ...], status: int, code: str, retryable: bool, next_step: str
) -> tuple[Refusal, ...]:
    return tuple(Refusal(r, status, code, retryable, next_step) for r in reasons)


_LABEL: Final[SdkClass] = "LabelRefused"
_VALIDATION = "VALIDATION_FAILED"
_PRECONDITION = "PRECONDITION_FAILED"

REFUSALS: Final[tuple[Refusal, ...]] = (
    Refusal(
        "delegation_required",
        401,
        "AUTH_INVALID",
        False,
        "Show `consent_link` to the person the call acts for, and only to that person, "
        "then retry after they consent.",
        "DelegationRequired",
        ("consent_link",),
    ),
    Refusal(
        "delegation_inactive",
        401,
        "AUTH_INVALID",
        False,
        "The delegation ended; the person grants it again.",
    ),
    Refusal("authorized_party", 401, "AUTH_INVALID", False, "Use a token minted for this client."),
    *_rows(
        ("audience_not_permitted", "group_not_registered", "grants_only"),
        403,
        "AUTH_INSUFFICIENT",
        False,
        "",
    ),
    *_rows(
        ("audience_required", "audience_conflict"),
        400,
        _VALIDATION,
        False,
        "Send one `audience` as a field, header or token claim.",
    ),
    Refusal("audience_unresolved", 422, _VALIDATION, False, "Post nothing under this audience."),
    Refusal(
        "derivation_required",
        422,
        _VALIDATION,
        False,
        "Send `derived_from`, `derived_from_run` or `labels`.",
        _LABEL,
        ("namespaces",),
    ),
    Refusal(
        "derivation_unknown",
        422,
        _VALIDATION,
        False,
        "Cite a run that exists, holds a read, is within its retention and belongs to the "
        "writer or its registered bot.",
        _LABEL,
        ("namespaces",),
    ),
    Refusal(
        "derived_from_mirror",
        422,
        _VALIDATION,
        False,
        "Do not store text derived from a mirror copy.",
        _LABEL,
        ("namespaces",),
    ),
    Refusal(
        "label_too_wide",
        422,
        _VALIDATION,
        False,
        "Narrow the inputs, or ask a holder of the declassify role.",
        _LABEL,
        ("namespaces",),
    ),
    Refusal(
        "preview_required",
        409,
        _PRECONDITION,
        False,
        "Run the dry run and confirm with its `preview_sha256`.",
    ),
    Refusal(
        "preview_changed",
        409,
        _PRECONDITION,
        False,
        "Repeat the dry run and confirm the new hash.",
    ),
    Refusal(
        "preview_mismatch",
        422,
        _VALIDATION,
        False,
        "Build the request from the preview, or preview again.",
    ),
    Refusal(
        "preview_stale", 409, _PRECONDITION, False, "Preview again and confirm the new preview."
    ),
    Refusal(
        "suppressions_full",
        409,
        _PRECONDITION,
        False,
        "A namespace admin removes entries, or a platform admin raises the setting.",
    ),
    Refusal(
        "preview_org_too_large",
        422,
        _VALIDATION,
        False,
        "Name the namespaces, at most 500 a preview, or a platform admin raises the setting.",
    ),
    Refusal(
        "description_lint",
        422,
        _VALIDATION,
        False,
        "Remove the named text or link, then save again.",
        carries=("finding",),
    ),
    Refusal(
        "audience_grants_entry_owned",
        409,
        _PRECONDITION,
        False,
        "Change the value in the operator entry.",
    ),
    Refusal(
        "public_grant_restricted",
        422,
        _VALIDATION,
        False,
        "Grant `public` only on content cleared for readers outside the org.",
    ),
    *_rows(
        (
            "run_label_unavailable",
            "derivation_pending",
            "rate_limiter_unavailable",
            "evidence_unavailable",
        ),
        503,
        "BACKEND_UNAVAILABLE",
        True,
        RETRY_AFTER,
    ),
    Refusal("rollout_incomplete", 503, "OVERLOADED", True, RETRY_AFTER),
    Refusal(
        "fleet_not_ready",
        409,
        _PRECONDITION,
        False,
        "Set the value once every replica runs this version.",
        carries=("setting",),
    ),
    Refusal("bot_flags_pending", 503, "AUTH_UNAVAILABLE", True, RETRY_AFTER),
    Refusal(
        "unknown_source",
        422,
        _VALIDATION,
        False,
        "Send one of the names the message lists, or leave `sources` out.",
        carries=("field", "index", "nearest"),
    ),
    Refusal(
        "sources_without_section",
        422,
        _VALIDATION,
        False,
        "Add `knowledge`, `catalog` or `live` to `sections`, or leave `sources` and `kinds` out.",
        carries=("field",),
    ),
    Refusal("person_grouping_denied", 422, _VALIDATION, False, "Drop the person grouping."),
    *_rows(
        ("window_too_wide", "pack_too_large"),
        422,
        _VALIDATION,
        False,
        "Narrow the window or the sections.",
    ),
    Refusal("export_running", 409, _PRECONDITION, True, "Wait for the running export."),
    Refusal(
        "reply_budget_too_small",
        422,
        _VALIDATION,
        False,
        "Narrow the call with the fields in `narrow`.",
        carries=("min_reply_chars", "bound_by", "narrow", "next_step"),
    ),
    Refusal(
        "order_recent_needs_a_word",
        422,
        "ORDER_RECENT_NEEDS_A_WORD",
        False,
        "Add a word, `contains` or a filter, or list documents by date with `knowledge.list`.",
    ),
    Refusal("chars_with_lines", 422, _VALIDATION, False, "Send one of the two fields."),
    Refusal(
        "items_with_source_uri",
        422,
        _VALIDATION,
        False,
        "Drop the single-document options from an items call, or read that document alone "
        "with `source_uri`.",
        carries=("fields",),
    ),
    Refusal(
        "bad_chars",
        422,
        _VALIDATION,
        False,
        "Send `chars.end` at least `chars.start`, or leave `end` out to read to the end.",
    ),
    Refusal(
        "include_turns_with_chars",
        422,
        _VALIDATION,
        False,
        "Read turns without `chars`, or send `chars` without `include_turns`.",
    ),
    Refusal(
        "bad_resume",
        422,
        _VALIDATION,
        False,
        "Send the `cut.next` the last page returned, unchanged.",
    ),
    Refusal(
        "source_uri_required",
        422,
        _VALIDATION,
        False,
        "Send `source_uri` for one document, or `items` for several.",
    ),
    *(
        Refusal(
            r,
            422,
            _VALIDATION,
            False,
            "Reference every set in the statement, and supply every set it names.",
            carries=("name",),
        )
        for r in ("doc_set_unreferenced", "doc_set_unsupplied")
    ),
    Refusal(
        "unknown_field",
        422,
        _VALIDATION,
        False,
        "Drop or correct the named field.",
        carries=("field",),
    ),
    Refusal(
        "limit_exceeded",
        422,
        _VALIDATION,
        False,
        "Send fewer, up to the named setting.",
        carries=("setting",),
    ),
)

REFUSALS_BY_REASON: Final[Mapping[str, Refusal]] = {r.reason: r for r in REFUSALS}


def next_step_for(detail: Mapping[str, Any]) -> str | None:
    """The step of the row for an error body's `reason` under its `code`; None when the
    pair has no row, the row names none, or the row's step is a retry and the body says a
    resend cannot pass (`retryable` false). A retry step reads the body's `retry_after_s`,
    and says `RETRY_SHORTLY` without one."""
    row = REFUSALS_BY_REASON.get(str(detail.get("reason") or ""))
    if row is None or row.code != detail.get("code") or not row.next_step:
        return None
    if row.next_step != RETRY_AFTER:
        return row.next_step
    if detail.get("retryable") is False:
        return None
    wait = detail.get("retry_after_s")
    if isinstance(wait, bool) or not isinstance(wait, int | float) or wait <= 0:
        return RETRY_SHORTLY
    return RETRY_AFTER.format(n=int(wait) if float(wait).is_integer() else wait)


__all__ = [
    "REFUSALS",
    "REFUSALS_BY_REASON",
    "RETRY_AFTER",
    "RETRY_SHORTLY",
    "SDK_CLASSES",
    "SDK_CLASS_CODES",
    "Refusal",
    "SdkClass",
    "next_step_for",
]
