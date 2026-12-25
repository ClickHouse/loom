"""The table contract a table profile declares, apart from the reader that reads it: the
refusals of a profile that breaks it, each row's access list and its body's format.

A contract 1 profile declares who reads its copies (`access`) and how a row's document
goes (`deletion_mode`):

- `namespace`: every reader of the source's namespace reads every copy, and the table
  maps no access column, or says it reads none (`acl_columns: ignore`).
- `per_document`: each row carries its access list (`acl_emails`, `acl_groups`,
  `acl_domains`, `acl_anyone`) and when that list was read upstream (`acl_checked_at`).
  A row whose list was read longer ago than the profile's `permission_lag_s`, or never,
  is sent to nobody.
- `column`: a row's document goes only when its `deleted` column says so; a row that is
  no longer in the table keeps its copy.
- `snapshot`: the table holds every document, so a row that is no longer in it loses its
  copy at the end of a whole listing, under the server's share guard.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from pydantic import ValidationError

from .._syntax import folded_revision, utf8_size
from ..sync_types import SyncAccess

# The access columns of a per-document table, as a profile maps them.
ACCESS_COLUMNS: Final = ("acl_emails", "acl_groups", "acl_domains", "acl_anyone", "acl_checked_at")
# The media type of each body format a row may name.
_MEDIA_TYPES: Final = {"text": "text/plain", "markdown": "text/markdown", "html": "text/markdown"}
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)

# Why a row's document is sent to nobody, as the reader's code for it.
Withheld = Literal["access_missing", "acl_stale"]


class ContractRefused(ValueError):
    """A table profile the contract refuses: `code` names the rule, `text` says what the
    profile must hold, naming keys and never a value, and `where` is the JSON path of the
    key the rule refuses, `$` for a rule over several."""

    def __init__(self, code: str, text: str, *, where: str = "$") -> None:
        super().__init__(text)
        self.code, self.text, self.where = code, text, where


def refusal_in(error: ValidationError) -> ContractRefused | None:
    """The first contract refusal among `error`'s, which pydantic wraps; None for none."""
    for found in error.errors():
        refused = found.get("ctx", {}).get("error")
        if isinstance(refused, ContractRefused):
            return refused
    return None


def declared_refusal(config: Mapping[str, object]) -> ContractRefused | None:
    """Why a profile's own keys break the contract before any is typed: no `contract`,
    no `access`, no `deletion_mode`, one that names both modes or the reserved `feed`,
    or other than one namespace; None otherwise."""
    if "contract" not in config:
        return ContractRefused(
            "contract_missing", "contract: 1 is required in a table profile", where="$.contract"
        )
    if "access" not in config:
        return ContractRefused(
            "access_mode_missing", "access is required: namespace or per_document", where="$.access"
        )
    mode = config.get("deletion_mode")
    where = "$.deletion_mode"
    if mode is None:
        return ContractRefused(
            "deletion_mode_missing", "deletion_mode is required: column or snapshot", where=where
        )
    if isinstance(mode, list) or (
        isinstance(mode, str) and "column" in mode and "snapshot" in mode
    ):
        return ContractRefused(
            "deletion_mode_both", "deletion_mode names one mode, not both", where=where
        )
    if mode == "feed":
        return ContractRefused(
            "deletion_mode_reserved", "deletion_mode feed is reserved", where=where
        )
    namespaces = config.get("namespaces")
    if isinstance(namespaces, list) and len(namespaces) != 1:
        return ContractRefused(
            "namespaces_not_one",
            "a contract 1 profile names exactly one namespace",
            where="$.namespaces",
        )
    return None


def answered_ms(value: object) -> int | None:
    """A time a statement answered as the text of its milliseconds; None for a NULL, a
    time before 1970 and anything that is no such text."""
    try:
        at = int(value) if isinstance(value, str) else -1
    except ValueError:
        return None
    return at if 0 <= at < 10**15 else None


def iso_time(at: int | None) -> str:
    """Milliseconds since 1970 as ISO 8601 with its offset; '' for no time."""
    return "" if at is None else (_EPOCH + timedelta(milliseconds=at)).isoformat()


def _entries(value: object) -> tuple[str, ...] | None:
    """An access column's entries, each trimmed, a blank one left out; None for a value
    that is no array of strings."""
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        return None
    return tuple(trimmed for entry in value if (trimmed := entry.strip()))


def access_of(row: Mapping[str, object], *, now_ms: int, lag_s: int) -> SyncAccess | Withheld:
    """The access list a body read's `row` carries, or why it carries none usable:
    `access_missing` for a NULL or unreadable `acl_at` or an access column of another
    type, `acl_stale` for a list read more than `lag_s` seconds before `now_ms`. Empty
    lists with `anyone` false are a list that admits nobody, sent so that the copy loses
    its earlier readers at once. A group is sent as it is: the server admits nobody by
    one until it knows the group's members. Case is the server's to fold."""
    checked = answered_ms(row.get("acl_at"))
    emails, groups, domains = (_entries(row.get(name)) for name in ACCESS_COLUMNS[:3])
    anyone = row.get("acl_anyone")
    if (
        checked is None
        or emails is None
        or groups is None
        or domains is None
        or anyone not in (0, 1)
        or any(utf8_size(entry) is None for entry in (*emails, *groups, *domains))
    ):
        return "access_missing"
    if now_ms - checked > lag_s * 1000:
        return "acl_stale"
    return SyncAccess(
        emails=emails,
        groups=groups,
        domains=domains,
        anyone=anyone == 1,
        checked_at=iso_time(checked),
    )


def revision_with_access(revision: str, acl_ms: int | None) -> str:
    """`revision` with the time the row's list was read, so a list read again changes
    the revision of a row whose content did not."""
    return folded_revision(revision, f"@acl:{'-' if acl_ms is None else acl_ms}")


def row_mime(body_format: str) -> str | None:
    """The media type a body of `body_format` is sent as: an HTML body is converted to
    Markdown first. None for a format the contract does not name."""
    return _MEDIA_TYPES.get(body_format)


__all__ = [
    "ACCESS_COLUMNS",
    "ContractRefused",
    "Withheld",
    "access_of",
    "answered_ms",
    "declared_refusal",
    "iso_time",
    "refusal_in",
    "revision_with_access",
    "row_mime",
]
