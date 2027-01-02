"""A pinned memory guards its key, whatever agent or session writes it: a memory.set or
memory.bulk_set that does not pin, an update, a copy and a restore are refused beside a
pinned row of the same key and scope (`fact_scope.scope_id`), the user's own or a shared one,
among the rows a write of its label set is judged beside (`label_scope.beside_write`)."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from server.auth import namespace_labels
from server.auth.context import current_auth
from server.core import naming
from server.core.error_summary import error_summary
from server.core.hashing import served_row_value
from server.core.logging_config import log_value
from server.memory.app import change_requests
from server.memory.app.set_commit import _peer_in_read_scope
from server.memory.domain import fact_scope, protection
from server.memory.domain.conflicts import pinned_key_text
from server.memory.domain.labels import LabelSet, row_label
from server.memory.domain.protection import AGENT, MemoryProtectedError, RefusedChange
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.temporal_sql import LIVE_STATUSES, past_end
from server.memory.store import conflict_candidates, protection_gate
from server.memory.store.conflict_candidates import PinnedHolder, WrittenLabel
from server.memory.store.rows import (
    Identity,
    MemoryRow,
    build_memory_version_row,
    row_field,
    served_now,
)

log = logging.getLogger(__name__)


def pinned_refusal(
    memory_key: str, blocker_id: str, *, advice: str = "", fields: Mapping[str, Any] | None = None
) -> HTTPException:
    """The 409 of a write to a key a pinned row holds; `blocker_id` names the row, "" for
    one the writer may not read. `advice` and `fields`: what `change_requests.offer` says of
    the change."""
    return HTTPException(
        status_code=409,
        detail={
            "code": "PINNED_CONFLICT",
            "message": pinned_key_text(memory_key, advice),
            "pinned_blocker_id": blocker_id,
            "peer_ids": [blocker_id] if blocker_id else [],
            "memory_key": memory_key,
            **(fields or {}),
        },
    )


async def offered_refusal(
    memory_key: str, blocker_id: str, change: RefusedChange | None
) -> HTTPException:
    """`pinned_refusal` with the request that puts `change` in front of a person, None for a
    pinned row the writer may not read."""
    advice, fields = await change_requests.offer(change)
    return pinned_refusal(memory_key, blocker_id, advice=advice, fields=fields)


def written_label(label: LabelSet | None) -> WrittenLabel:
    """`label` (None: unlabelled), the label the request computed for its row, as its pin
    guard judges it (`_written`): with whether every item it carries admits the caller,
    as the request's settlement of them found (`Resolved.names_items`)."""
    if label is None:
        return _written(0, ())
    resolved = label.resolved
    items_read = resolved.names_items if resolved is not None else None
    return _written(label.label_set_id, label.entries, items_read=items_read)


async def entries_held(org: str, entries: Sequence[str]) -> bool | None:
    """Whether the request holds every one of `entries` now, at the gate
    (`namespace_labels.entries_held`): what a pin guard asks of an entry of a write's own
    label set that its label scope did not find held
    (`conflict_candidates.pinned_key_holders`). None where the gate could not verify a
    reach or its check failed: whether the caller reads the set is unknown, so the write
    is refused 503 whatever pins the set holds."""
    try:
        return await namespace_labels.entries_held(org, entries)
    except Exception as e:  # noqa: BLE001 — a failed gate check answers 503, never itself
        log.warning("pin guard gate check of org %s failed: %s", log_value(org), error_summary(e))
        return None


def _written(
    label_set_id: int, entries: Iterable[str], *, items_read: bool | None = None
) -> WrittenLabel:
    """The label set `label_set_id` naming `entries` as the pin guard of a row stored with
    it judges it (`conflict_candidates.pinned_key_holders`): `unattended` for a write with
    no caller, which is told of every pinned row it finds but where it is judged as no
    principal (`label_scope.is_judged`), or judges its peers so, a row under another agent,
    user or session among them (`label_scope.judging_peers`). `items_read`: whether every
    item it carries admits the caller, as the request's settlement of them found
    (`written_label`; a share's, `share.Share.items_read`); None for a label no check of
    this request answers, the one a restore or an update that keeps its row's label
    writes."""
    return WrittenLabel(
        label_set_id, tuple(entries), unattended=current_auth() is None, items_read=items_read
    )


def held_change(
    holder: PinnedHolder, written: Any, value: Any, *, apart: bool
) -> RefusedChange | None:
    """The new text `value` of `written`, a version row or a call's input, refused beside
    `holder`; None for one the writer may not read. `apart`: the row is stored labelled,
    so its text is asked of nobody."""
    if not _readable(holder):
        return None
    return RefusedChange(
        org=str(row_field(written, "org")),
        namespace=str(row_field(written, "namespace")),
        memory_id=holder.memory_id,
        memory_key=str(row_field(written, "memory_key")),
        version=holder.version,
        action="text",
        value=value,
        users=frozenset({holder.user_id, str(row_field(written, "user_id"))}),
        high=holder.high or row_field(written, "sensitivity") == HIGH,
        # What `holder` is labelled with is not read: a labelled text is asked of nobody.
        apart=apart,
    )


def blocker_id(holder: PinnedHolder) -> str:
    """The id a refusal names: "" for a row the writer may not read."""
    return holder.memory_id if _readable(holder) else ""


def refuses(
    holder: PinnedHolder,
    sha: str,
    head: MemoryRow | Mapping[str, Any] | None = None,
    *,
    valid_to: datetime | None,
) -> bool:
    """Whether `holder` refuses an unpinned row of the text `sha` in its key and scope.
    One whose own `valid_to` has passed is refused over the holder itself alone, whose text
    it would replace: beside another identity's pin it says what held until then.
    `head` is the live row the write replaces, None for one the writer may not read and for
    a row stored for readers it does not reach (`reaches_past`): a text it serves in that
    scope already stays.
    The holder's own text passes, except over the holder itself, which would lose its pin,
    and for a writer who may not read it, whom it would tell the text."""
    if not holder.own and past_end(None, valid_to):
        return False
    return not _keeps_text(head, sha, holder.scope_id) and (
        holder.own or holder.content_sha256 != sha or not _readable(holder)
    )


def refusing(
    holder: PinnedHolder | None,
    sha: str,
    head: MemoryRow | Mapping[str, Any] | None = None,
    *,
    valid_to: datetime | None,
) -> PinnedHolder | None:
    """The row a refusal of an unpinned row of the text `sha` names, of `holder` and the
    rows beside it under the write's other names (`PinnedHolder.each_name`, `refuses`):
    the first that refuses and that the writer may read, else the first hidden one, so
    which row is named never tells whether a hidden pin of one name outranks a readable
    one of the other (`_named`); None where none refuses, or there is no holder. `head` is
    the writer's served version, None where the stored row reaches a reader it does not
    (`reaches_past`): a text it serves in that scope already stays beside each, as beside
    one (`refuses`)."""
    if holder is None:
        return None
    return _named([h for h in holder.each_name if refuses(h, sha, head, valid_to=valid_to)])


def _named(rows: Sequence[PinnedHolder]) -> PinnedHolder | None:
    """Of the ranked `rows`, one of each name, the one an answer names: the first the writer
    may read, else the first. Within one name only the top-ranked row is read, so a newer
    row the writer may not read still stands in front of an older one it may."""
    return next((h for h in rows if _readable(h)), rows[0] if rows else None)


def outranked(holder: PinnedHolder) -> bool:
    """Whether an agent's new pin or pinned text would stand beside a row of another
    identity that a person stands behind, over which reads would rank it."""
    return not holder.own and bool(holder.held_by)


def reaches_past(served: Any, stored: WrittenLabel) -> bool:
    """Whether a row stored with the label `stored` over `served`, the version it revises or
    is served, reaches a reader `served` does not: `stored` lacks an entry of that version's
    label, as a labelled revision or a share of a kept version lacks its kept entry, or
    lacks the items it carries, as a disclosure does. Its text is new to that reader, so
    saying it again restates nothing beside a pinned row (`refusing`, `pin_stands`,
    `refuse_beside_pin`)."""
    if served is None:
        return False
    entries, _removed = row_label(served)
    held = WrittenLabel(int(row_field(served, "label_set_id") or 0), entries)
    return not set(entries) <= set(stored.entries) or (
        held.carries_items and not stored.carries_items
    )


def pin_stands(
    head: MemoryRow | Mapping[str, Any] | None, scope_id: str, *, restated: bool
) -> bool:
    """Whether a pinned version over `head`, the writer's own row, gives the reads of
    `scope_id` no new pinned text: it says again (`restated`) what the pinned head serves
    there. One over a protected head is the commit's to judge."""
    if head is None or not row_field(head, "pinned"):
        return False
    sha = str(row_field(head, "content_sha256"))
    return protection.is_protected(head) or (restated and _keeps_text(head, sha, scope_id))


async def pin_refusal(
    holder: PinnedHolder | None, written: Any, value: Any, *, apart: bool
) -> MemoryProtectedError | None:
    """The 423 of an agent's new pin or pinned text, the `value` of `written` stored labelled
    or not (`apart`, `held_change`), beside `holder` or a row beside it under the write's
    other names that a person stands behind (`outranked`), where only people change
    protected memories; None where it may stand. It names the first such row the writer
    may read, else the first (`_named`), so which row it names never tells whether a hidden
    one outranks a readable one of the other name."""
    rows = [] if holder is None else [h for h in holder.each_name if outranked(h)]
    over = _named(rows)
    if over is None or not await protection_gate.of(
        str(row_field(written, "org")), str(row_field(written, "namespace"))
    ):
        return None
    named = _readable(over)
    return MemoryProtectedError(
        str(row_field(written, "memory_key")),
        over.held_by,
        "text",
        memory_id=over.memory_id if named else "",
        version=over.version if named else 0,
        change=held_change(over, written, value, apart=apart),
    )


async def refuse_beside_pin(
    row: Mapping[str, Any],
    *,
    ch: Any,
    head: MemoryRow | None = None,
    value: Any = None,
    items_read: bool | None = None,
) -> None:
    """Refuse (409 PINNED_CONFLICT) the version row `row`, about to be written over `head`,
    where a pinned row holds its key and scope. One that pins, a proposal or a retired row
    passes, and so does one that keeps the text of `head`, unless it brings that text back
    to reads, or to readers `head` does not reach (`reaches_past`: a share of a kept row, a
    labelled row's disclosure): none of them asks, but for a new text under an agent's own
    pin, which may stand beside no protected row (423, `pin_refusal`). `value`: the new
    text, where `row` does not hold it yet. The holders are those memory.set reads for a
    row of its label set, whichever name `row` is stored under
    (`conflict_candidates.pinned_key_holders`): the target's, and for a labelled row the
    pinned rows of its own set in the shadow. `items_read`: whether every item of `row`'s
    label admits the caller, as the request's settlement of them found (a share's,
    `share.Share.items_read`, or a caller's revision's joined label, by the writer's
    check); None for a label no check of the request answers."""
    sha, scope_id = str(row["content_sha256"]), fact_scope.scope_id(row["tags"], row["session_id"])
    pins = bool(row["pinned"])
    if pins and not (row["pinned_by"] == AGENT and protection_gate.judges()):
        return
    written = _written(
        int(row.get("label_set_id") or 0), row.get("input_namespaces") or (), items_read=items_read
    )
    if row["status"] not in LIVE_STATUSES or (
        _keeps_text(head, sha, scope_id, row) and not reaches_past(head, written)
    ):
        return
    key = str(row["memory_key"])
    target = naming.target_of(str(row["namespace"]))
    writer = Identity(
        **{field: row[field] for field in Identity.model_fields} | {"namespace": target}
    )
    holders = await conflict_candidates.pinned_key_holders(
        ch,
        writer,
        [key],
        [scope_id],
        others=pins,
        written=written,
        held_now=entries_held,
    )
    holder = holders.get((key, scope_id))
    text = served_row_value(row) if value is None else value
    # Stored in the shadow: a label of items alone names no namespace.
    apart = naming.is_shadow(str(row["namespace"]))
    if pins:
        if over := await pin_refusal(holder, row, text, apart=apart):
            await change_requests.explain(over)
            raise over
    elif (blocking := refusing(holder, sha, valid_to=row["valid_to"])) is not None:
        change = held_change(blocking, row, text, apart=apart)
        raise await offered_refusal(key, blocker_id(blocking), change)


async def refuse_relabelled(
    head: MemoryRow, columns: Mapping[str, Any], *, ch: Any, items_read: bool | None = None
) -> None:
    """Refuse, as `refuse_beside_pin` does, the next version of `head` stored with `columns`
    in place of its own name and label columns, its text and the rest as they are: a
    share's dry run, a labelled row's disclosure by id, its preview too, and a kept row's
    disclosure preview, judged as the copy its confirm writes. Where that label reaches
    readers `head` does not (`reaches_past`), its text is new to them, and a pinned row of
    another text holds the key against it. `items_read`: as `refuse_beside_pin` takes
    it."""
    row = build_memory_version_row(head, **columns)
    await refuse_beside_pin(row, ch=ch, head=head, items_read=items_read)


async def refuse_new_text(
    head: MemoryRow,
    value: Any,
    sha: str,
    tags: Sequence[str],
    columns: Mapping[str, Any],
    *,
    ch: Any,
    items_read: bool | None = None,
) -> bool:
    """Refuse, as `refuse_beside_pin` does, a new text `value`, of the hash `sha`, with `tags`, for
    the live row `head` beside a pinned row, before it is embedded: no status its conflict
    check gives it changes the answer. `columns`: what the revision stores beside the text
    in place of the head's, who stands behind it and the label beside whose set's pinned
    rows it is judged (none: the head's), with `items_read` as `refuse_beside_pin` takes
    it. False for a revision not asked about: one that keeps the text or is over a row that
    is not live is for `refuse_beside_pin`, once it has its status."""
    if sha == head.content_sha256 or head.status not in LIVE_STATUSES:
        return False
    row = dict(head) | {"content_sha256": sha, "tags": tags, **columns}
    await refuse_beside_pin(row, ch=ch, head=head, value=value, items_read=items_read)
    return True


def _readable(holder: PinnedHolder) -> bool:
    """Whether the writer may read `holder`: inside its read scope and its label scope."""
    return not holder.hidden and _peer_in_read_scope(holder)


def _keeps_text(
    head: MemoryRow | Mapping[str, Any] | None,
    sha: str,
    scope_id: str,
    row: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a write of the text `sha` over `head` shows the reads of `scope_id` nothing
    new: `head` holds that text there, and reads serve it now or will not serve `row`, the
    version written, either."""
    return (
        head is not None
        and row_field(head, "content_sha256") == sha
        and fact_scope.scope_id(row_field(head, "tags"), row_field(head, "session_id")) == scope_id
        and (served_now(head) or (row is not None and not served_now(row)))
    )
