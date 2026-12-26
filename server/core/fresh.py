"""What a fresh read of one cited item answers: the item's current state upstream, read
through its source's own credential at `read_at`, and whether it changed against the
stored copy (`Fresh`), or why no current state could be read (`FreshUnavailable`). A fresh
read of an entity answers the rows its kind's live operation read for its key instead.

`FreshItem` names the stored copy a fresh read re-reads: its source, its upstream id and
the revision and content hash the copy was written with. The copy is never written by a
fresh read; an item that is gone, moved or changed asks its source's sync to run.

No I/O: the live plane, which reads the item (`server.live.app.fresh`), and every reply
model that carries the answer import these values.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer

from server.core.content_tag import CONTENT

# present: the item reads as it is now; gone: deleted or archived upstream; moved: out of
# the source's scope; no_access: the caller may not read it now; unknown: the upstream did
# not say (a not-found its kind's evidence does not confirm), which is never `gone`.
FreshState = Literal["present", "gone", "moved", "no_access", "unknown"]
# no_binding: no reader for the item's kind, address or credential, or for an entity no
# live operation of its kind, a binding whose source or operation is gone, or one that
# refuses the key; not_permitted: a connected source whose owner no longer has standing,
# a connected source read other than in its owner's own sign-in session, a mirrored copy
# or a connected source's copy read for an audience other than the caller or the person
# it reads as (`LiveReach.narrowed`), a namespace the caller may not read, or an entity's
# live operation the caller may not run; excluded: one of the source's exclusion rules
# removes the copy, so nothing is read.
FreshUnavailableReason = Literal[
    "no_binding", "rate_limited", "deadline", "unavailable", "not_permitted", "excluded"
]
# What a search's live recheck of the caller's access to one hit found
# (`permission_recheck.recheck`): the caller may read the item now, may not, or the
# source gave no answer.
RecheckOutcome = Literal["admits", "denies", "unavailable"]

# The longest value of each field; a longer upstream value is cut to it, never refused.
REVISION_MAX: Final = 256  # not a setting: a bound of the reply's shape
STATUS_MAX: Final = 64  # not a setting: a bound of the reply's shape
TITLE_MAX: Final = 1024  # not a setting: a bound of the reply's shape
PERMALINK_MAX: Final = 4096  # not a setting: a bound of the reply's shape


class Fresh(BaseModel):
    """The item's current state. A `no_access` answer holds nothing else.

    An entity's live read compares no copy: `changed` is false, `state` is `present` when
    its operation read rows and `unknown` when it read none, and `rows` holds them."""

    read_at: datetime
    changed: bool
    state: FreshState
    # The upstream's revision stamp of the item, as its sync stores it. It and `permalink`
    # set no `max_length`: the MCP answer fences both on a copied item
    # (`UNTRUSTED_FIELDS_UNDER`), which lengthens them, so the reader cuts them instead.
    revision: Annotated[str | None, CONTENT] = None
    source_modified_at: datetime | None = None
    # open, closed, archived or deleted, where the kind says.
    status: str | None = Field(default=None, max_length=STATUS_MAX)
    title: str | None = Field(default=None, max_length=TITLE_MAX)
    permalink: Annotated[str | None, CONTENT] = None
    # An entity's live read alone: the rows its kind's live operation read for its key,
    # one object per row keyed by column, as the live source served them to the caller
    # (its field classes masked, within its byte bound). Never stored.
    rows: Annotated[list[dict[str, Any]] | None, CONTENT] = None
    # With `rows`: true when the operation read more rows than `rows` holds, cut by its
    # own bound or by the reply budget.
    rows_cut: bool = False

    @model_serializer(mode="wrap")
    def _rows_of_an_entity(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # `rows` and `rows_cut` ride only on an entity's live read.
        data: dict[str, Any] = handler(self)
        if self.rows is None:
            data.pop("rows", None)
            data.pop("rows_cut", None)
        return data


class FreshUnavailable(BaseModel):
    reason: FreshUnavailableReason
    # Seconds until the source's budget lets the next call out, when rate limited.
    retry_after_s: float | None = None


def outcome(state: str, changed: bool) -> str:
    """The label a served fresh read is counted by, in the request ledger and in
    `loom.fetch.fresh_total`: `changed` or `unchanged` while the item is present upstream,
    else its state. A read that was not made counts by its `FreshUnavailableReason`."""
    if state != "present":
        return state
    return "changed" if changed else "unchanged"


@dataclass(frozen=True, slots=True)
class FreshItem:
    """One stored copy to re-read."""

    org: str
    # Where the source is registered: the namespace the caller named, never a mirror.
    namespace: str
    source_name: str
    kind: str
    # The copy's upstream id (its `ingested_from`).
    upstream_id: str
    # The revision and content hash the copy was written with.
    stored_revision: str
    stored_sha256: str
    # The copy sits in its namespace's mirror, each item under its own access list.
    mirrored: bool
    source_uri: str = ""
    # The copy's own namespace: the mirror for a mirrored copy.
    copy_namespace: str = ""
    # The registration id the mirrored copy names; '' outside a mirror.
    source_id: str = ""
    # The copy's metadata fields the kind's reader compares when a change leaves the
    # revision as it was (its registered `stored`); read-only, out of the hash.
    stored: Mapping[str, str] = field(default=MappingProxyType({}), hash=False)
