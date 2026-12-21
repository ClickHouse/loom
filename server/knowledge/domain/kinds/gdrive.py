"""The `gdrive` kind's spec: its files and meeting exports, located by file id. A Drive
source is rolling (`rolling.rolling_of`): its options set the window and whether a copy is
derived again before it ends."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.knowledge.domain import rolling
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    OptionSpec,
    by_item_id,
    capabilities,
    last_complete,
    parse_bool,
)
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import (
    GDRIVE_FORMATS_MIGRATION,
    GDRIVE_ROLLING_MIGRATION,
    ITEM_FIELDS,
    KnowledgeSource,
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


# How many days each copy is kept (`rolling.rolling_of`); past the terms' ceiling only
# with a terms attestation (`check`).
ROLLING_DAYS = OptionSpec(
    key=rolling.DAYS_KEY,
    default=rolling.DEFAULT_DAYS,
    parse=_days,
    expects=f"a whole number of days, {rolling.MIN_DAYS} to {rolling.MAX_ATTESTED_DAYS}",
    gate=GDRIVE_ROLLING_MIGRATION,
)
# Whether a copy is derived again before its window ends; off, a copy is only removed.
ROLLING_REDERIVE = OptionSpec(
    key=rolling.REDERIVE_KEY,
    default=True,
    parse=parse_bool,
    expects="true or false",
    gate=GDRIVE_ROLLING_MIGRATION,
)


def check(merged: Mapping[str, Any]) -> None:
    """ValueError for a window past the terms' ceiling on a source without a terms
    attestation."""
    days = merged.get(rolling.DAYS_KEY)
    if type(days) is int and days > rolling.CEILING_DAYS and not rolling.attested(merged):
        raise ValueError(
            f"{rolling.DAYS_KEY}: {days} is past this source's {rolling.CEILING_DAYS}-day "
            f"limit; an org admin's terms attestation raises it to {rolling.MAX_ATTESTED_DAYS}"
        )


def admin_choice_of(src: KnowledgeSource) -> Rung | None:
    """The mode a Drive source's options choose, which its contract card shows as the admin's
    choice: `rolling(rolling_days)`; None for a source that is not rolling."""
    window = rolling.rolling_of(src)
    return Rung("rolling", days=window.days) if window is not None else None


SPEC = KindSpec(
    kind="gdrive",
    item_types=tuple(ITEM_FIELDS["gdrive"]),
    document_item_types=frozenset({"", "meeting_transcript"}),
    options=(AUTHOR_TAGS, INCLUDE_COMMENTS, ROLLING_DAYS, ROLLING_REDERIVE),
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
)

__all__ = [
    "INCLUDE_COMMENTS",
    "ROLLING_DAYS",
    "ROLLING_REDERIVE",
    "SPEC",
    "admin_choice_of",
    "check",
    "document_id",
    "synced_at",
]
