"""The `gdrive` kind's spec: its files and meeting exports, located by file id. A Drive
source is rolling (`rolling.rolling_of`): its options set the window and whether a copy is
derived again before it ends. An org admin's record of the content owner's written
permission (`terms_attestation`) lifts the terms' ceiling (`kinds.ceiling_of`): the source
then keeps its copies as any source does, unless it sets a window of its own."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from server.core.datetimes import iso_seconds, utc_now
from server.core.hashing import sha256_text
from server.knowledge.domain import rolling
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    REMOVE,
    KindLag,
    KindSpec,
    OptionSpec,
    answer_withheld,
    by_item_id,
    capabilities,
    last_complete,
    parse_bool,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import (
    GDRIVE_FORMATS_MIGRATION,
    GDRIVE_ROLLING_MIGRATION,
    ITEM_FIELDS,
    TERMS_ATTESTATION_MIGRATION,
)

document_id = by_item_id("file_id")
synced_at = last_complete

# Whether each file's copy ends with its comments. A change requests no pass: a file takes
# it at its next write.
INCLUDE_COMMENTS = OptionSpec(
    key="include_comments",
    default=False,
    parse=parse_bool,
    expects="true or false",
    gate=GDRIVE_FORMATS_MIGRATION,
)


def _days(value: Any) -> int:
    if type(value) is not int or not rolling.MIN_DAYS <= value <= rolling.MAX_ATTESTED_DAYS:
        raise ValueError
    return value


# The rolling window, in days (`rolling.rolling_of`); past the terms' ceiling only with a
# terms attestation (`check`).
ROLLING_DAYS = OptionSpec(
    key=rolling.DAYS_KEY,
    default=rolling.DEFAULT_DAYS,
    parse=_days,
    expects=(
        f"a whole number of days, {rolling.MIN_DAYS} to {rolling.CEILING_DAYS}, or to "
        f"{rolling.MAX_ATTESTED_DAYS} with a terms attestation"
    ),
    gate=GDRIVE_ROLLING_MIGRATION,
)
# Whether a copy is derived again before its window ends (off: strict mode).
ROLLING_REDERIVE = OptionSpec(
    key=rolling.REDERIVE_KEY,
    default=True,
    parse=parse_bool,
    expects="true or false",
    gate=GDRIVE_ROLLING_MIGRATION,
)


REFERENCE_MAX_CHARS: Final = 500  # not a setting: wire contract, an attestation's reference


def _attestation(value: Any) -> object:
    """`{"reference": text}` as stored: when it was recorded and the reference's SHA-256,
    never the text, which only the update's audit row keeps; `REMOVE` for a blank
    reference, which withdraws the attestation. ValueError for any other value."""
    if not isinstance(value, Mapping) or set(value) != {"reference"}:
        raise ValueError
    reference = value["reference"]
    if not isinstance(reference, str) or len(reference) > REFERENCE_MAX_CHARS:
        raise ValueError
    if not reference.strip():
        return REMOVE
    return {"at": iso_seconds(utc_now()), "sha256": sha256_text(reference)}


# An org admin's record of the content owner's written permission to keep the source's
# copies with no window: only a person over HTTP sends it, and the entry never answers it.
TERMS_ATTESTATION = OptionSpec(
    key=rolling.ATTESTATION_KEY,
    default=None,
    parse=_attestation,
    expects=(
        f"an object {{reference}}, the permission's reference in at most "
        f"{REFERENCE_MAX_CHARS} characters; '' withdraws it"
    ),
    person_only=True,
    gate=TERMS_ATTESTATION_MIGRATION,
    answer=answer_withheld,
)


def check(merged: Mapping[str, Any]) -> str | None:
    """The refusal of a window past the terms' ceiling on a source without a terms
    attestation, a withdrawal's among them; None for any other options."""
    days = merged.get(rolling.DAYS_KEY)
    if type(days) is int and days > rolling.CEILING_DAYS and not rolling.attested(merged):
        return (
            f"{rolling.DAYS_KEY}: {days} is past this source's {rolling.CEILING_DAYS}-day "
            f"limit without a terms attestation; set it to {rolling.CEILING_DAYS} or less in "
            "the same call"
        )
    return None


def corpora(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """The change list corpora a source of `items` reads: each shared drive item's, and the
    account's own ('') unless every item is a shared drive."""
    drives = sorted({str(i["id"]) for i in items if i["type"] == "shared_drive"})
    own = any(i["type"] != "shared_drive" for i in items)
    return ["", *drives] if own else drives


def in_named_drive(corpus: str, change: Mapping[str, Any], drives: Collection[str]) -> bool:
    """Whether `change`, read from the account's own corpus (''), is of a file in a shared
    drive that `drives` names, whose own corpus reports it."""
    f = change.get("file")
    return not corpus and isinstance(f, dict) and str(f.get("driveId") or "") in drives


SPEC = KindSpec(
    kind="gdrive",
    item_types=tuple(ITEM_FIELDS["gdrive"]),
    document_item_types=frozenset({"", "meeting_transcript"}),
    options=(AUTHOR_TAGS, INCLUDE_COMMENTS, ROLLING_DAYS, ROLLING_REDERIVE, TERMS_ATTESTATION),
    author_tags_default=frozenset(),
    ceiling=Terms("bounded", rolling.CEILING_DAYS),
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="Y",
        complete_enumeration="Y",
        document_permissions="Y",
        identities="Y",
        service_auth="Y",
        live_ops="Y",
        revisions="Y",
        subscriptions="Y",
    ),
    lag=KindLag(
        freshness_target_s=FRESHNESS_TARGET_S["gdrive"],
        deletion_s=26 * 3600,
        permissions_s=60 * 60,
    ),
    facet_prefixes=FACET_PREFIXES,
    kind_tag_prefixes=(),
    document_id=document_id,
    synced_at=synced_at,
    check=check,
    raised_by=TERMS_ATTESTATION.key,
)

__all__ = [
    "INCLUDE_COMMENTS",
    "ROLLING_DAYS",
    "REFERENCE_MAX_CHARS",
    "ROLLING_REDERIVE",
    "SPEC",
    "TERMS_ATTESTATION",
    "check",
    "corpora",
    "document_id",
    "synced_at",
]
