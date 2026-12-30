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
from server.core import label_scope, naming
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
from server.memory.store.rows import Identity, MemoryRow, row_field, served_now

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
    no caller. A row a revision writes keeps its label, whose items no check of this
    request answers (`items_read` None)."""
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
    `head` is the live row the write replaces, None for one the writer may not read: a text
    it serves in that scope already stays.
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
    which row is named never tells whether a hidden pin outranks a readable one; None
    where none refuses, or there is no holder. `head` is the writer's served version, None
    where the stored row reaches a reader it does not (`reaches_past`): a text it serves in
    that scope already stays beside each, as beside one (`refuses`)."""
    if holder is None:
        return None
    blocking = [h for h in holder.each_name if refuses(h, sha, head, valid_to=valid_to)]
    return next((h for h in blocking if _readable(h)), blocking[0] if blocking else None)


def outranked(holder: PinnedHolder) -> bool:
    """Whether an agent's new pin or pinned text would stand beside a row of another
    identity that a person stands behind, over which reads would rank it."""
    return not holder.own and bool(holder.held_by)


def reaches_past(served: Any, label: LabelSet | None) -> bool:
    """Whether a row stored with `label` over `served`, the version its writer is served,
    reaches a reader `served` does not: `label` lacks an entry of that version's label, as
    a labelled revision of a kept version lacks its kept entry, or lacks the items it
    carries, as a disclosure does. Its text is new to that reader, so saying it again
    restates nothing beside a pinned row (`refusing`, `pin_stands`). A label set that
    carries items has another id than that of its entries alone
    (`label_scope.label_identity`)."""
    if served is None:
        return False
    entries, _removed = row_label(served)
    if not set(entries) <= set(label.entries if label is not None else ()):
        return True
    set_id = int(row_field(served, "label_set_id") or 0)
    items = bool(set_id) and set_id != label_scope.label_identity(entries, 0)
    return items and not (label is not None and (label.item_set_id or label.items))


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
    or not (`apart`, `held_change`), beside `holder` (`outranked`), where only people change
    protected memories; None where it may stand. A pinning write reads no row of its own
    writer (`others`), and a row a person stands behind ranks first, so `holder` is the one
    of any name that would be outranked."""
    if holder is None or not outranked(holder):
        return None
    if not await protection_gate.of(
        str(row_field(written, "org")), str(row_field(written, "namespace"))
    ):
        return None
    named = _readable(holder)
    return MemoryProtectedError(
        str(row_field(written, "memory_key")),
        holder.held_by,
        "text",
        memory_id=holder.memory_id if named else "",
        version=holder.version if named else 0,
        change=held_change(holder, written, value, apart=apart),
    )


async def refuse_beside_pin(
    row: Mapping[str, Any], *, ch: Any, head: MemoryRow | None = None, value: Any = None
) -> None:
    """Refuse (409 PINNED_CONFLICT) the version row `row`, about to be written over `head`,
    where a pinned row holds its key and scope. One that pins, a proposal or a retired row
    passes, and so does one that keeps the text of `head`, unless it brings that text back
    to reads: none of them asks, but for a new text under an agent's own pin, which may
    stand beside no protected row (423, `pin_refusal`). `value`: the new text, where `row`
    does not hold it yet. The holders are those memory.set reads for a row of its label
    set, whichever name `row` is stored under (`conflict_candidates.pinned_key_holders`):
    the target's, and for a labelled row the pinned rows of its own set in the shadow."""
    sha, scope_id = str(row["content_sha256"]), fact_scope.scope_id(row["tags"], row["session_id"])
    pins = bool(row["pinned"])
    if pins and not (row["pinned_by"] == AGENT and protection_gate.judges()):
        return
    if row["status"] not in LIVE_STATUSES or _keeps_text(head, sha, scope_id, row):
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
        written=_written(int(row.get("label_set_id") or 0), row.get("input_namespaces") or ()),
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


async def refuse_new_text(
    head: MemoryRow,
    value: Any,
    sha: str,
    tags: Sequence[str],
    standing_columns: Mapping[str, Any],
    *,
    ch: Any,
) -> bool:
    """Refuse, as `refuse_beside_pin` does, a new text `value`, of the hash `sha`, with `tags` and
    with who stands behind it (`standing_columns`), for the live row `head` beside a pinned
    row, before it is embedded: no status its conflict check gives it changes the answer.
    False for a revision not asked about: one that keeps the text or is over a row that is
    not live is for `refuse_beside_pin`, once it has its status."""
    if sha == head.content_sha256 or head.status not in LIVE_STATUSES:
        return False
    row = dict(head) | {"content_sha256": sha, "tags": tags, **standing_columns}
    await refuse_beside_pin(row, ch=ch, head=head, value=value)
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
