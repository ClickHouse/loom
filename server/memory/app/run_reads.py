"""The record of which namespaces each run read (docs/features/runs.md).

Before a content reply leaves, `record_reply` writes each namespace the reply serves an
item from, with the namespace's incarnation, under the request's run when that run is in
the caller's family (`server.memory.domain.labels`), and, for a bot, under its token's run
key too. The record is one waited insert every replica can read
(`server.memory.store.run_reads`). A bot that can write is served only a read whose record
was stored: otherwise its reply is refused, 503 `run_label_unavailable`, and nothing it
read reaches it. A person's read is served whatever the store says: its run is marked
incomplete instead, with a plain insert that lands while the quorum is lost. A read-only
bot without a companion writer records nothing, because nothing it reads can be written.

Nothing is written before every live replica runs the table's migration (`_gate`): an
older replica's erasure has no step for it. Once that held, a fleet that loses it (an
older build serves again) refuses the reads of bots that can write with the fleet gate's
one refusal, and marks a person's run incomplete.

Each mirrored document the reply serves, noted by its handler or carried by a served
shadow row's item set, is an item entry: one row per hold (the family-checked request run
and the MCP session's run) and one under the reader's writer identity key (`writer_key`),
which a later write in another run of the same writer finds within
`labels_token_run_window_s`. Items are recorded once every live replica runs
`label_scope.PER_ITEM_MIGRATION`. A failed record of items leaves an `item_incomplete`
marker under each of those keys, and when that fails too the read is refused for a person
as for a bot.

`reads_of` reads a run's record back, following `parent` rows to the runs it continues;
`cited` reads the record of a run a write cites, once the writer may cite it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel

from server.auth import (
    bot_flags,
    machines,
    namespace_labels,
    own_namespace,
    reach,
    reader_identity,
)
from server.core import instances, label_scope, naming, pg
from server.core.datetimes import naive_utc_now, naive_utc_now_ms, to_naive_utc
from server.core.errors import (
    RUN_LABEL_UNAVAILABLE_TEXT,
    DerivationUnknownError,
    OverloadedError,
    RunLabelUnavailableError,
)
from server.core.label_scope import ItemRef
from server.core.ttl_cache import TtlCache
from server.memory.domain import labels
from server.memory.domain.labels import Claims, ItemEntry, Principal
from server.memory.domain.run_reads import (
    BEGIN,
    INCOMPLETE,
    ITEM,
    ITEM_INCOMPLETE,
    PARENT,
    PARENT_CHAIN_MAX,
    READ,
    READS_MAX,
    WRITER_KEY_PREFIX,
    BeginRow,
    RunReads,
    ServedEntry,
    entry_text,
    subjects_of,
)
from server.memory.store import run_reads as store
from server.memory.store import run_reads_pg
from server.observability import metrics, run_context
from server.operations.base import Role, grant_rank
from server.operations.content import returns_content
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.core.request_work import Served
    from server.operations.base import Operation

log = logging.getLogger(__name__)

# A failed statement of the record; the run-begin path refuses on it.
RunReadsUnavailable = store.RunReadsUnavailable

Gate = Literal["open", "closed", "lost"]

# How long a process takes a row it stored under a run as still held: once an erasure
# deletes the row, a later read stores it again within this time.
_REWRITE_S: Final = 300
# The rows a process stored, so a second reply over the same namespaces writes nothing.
# Put only once an insert is acknowledged.
_seen: TtlCache[tuple[str, str, str, str, int, str], bool] = TtlCache(
    _REWRITE_S, name="run_reads_seen", maxsize=200_000
)


def _identity_rewrite_s() -> int:
    """How long after storing an item entry under a writer identity key a process stores it
    again at the earliest: an eighth of the window, so the newest read the key holds is
    never older than that."""
    return max(1, int(settings.labels_token_run_window_s) // 8)


def _item_rewrite_s(key: str) -> int:
    """How long after storing an item entry under run key `key` a process stores it again
    at the earliest: under a writer identity key `_identity_rewrite_s`, under a run, whose
    entries count at any age, `_REWRITE_S`, as for its namespace rows."""
    return _identity_rewrite_s() if key.startswith(WRITER_KEY_PREFIX) else _REWRITE_S


# An item entry as a process stored it: the org, the run key, the mirror, the item, the
# context it was read in (the person read as, the delegator, the audience), and the end
# user and session it was read for, each of which an erasure scope holds apart.
_ItemSeen = tuple[str, str, str, str, str, str, str, str, str]
# The monotonic time a process stored each item entry, compared with `_item_rewrite_s` of
# its key as the setting stands at each lookup, and kept for the longer of the two bounds.
# Put only once an insert is acknowledged.
_items_seen: TtlCache[_ItemSeen, float] = TtlCache(
    lambda: max(_REWRITE_S, _identity_rewrite_s()),
    name="memory.run_reads_items_seen",
    maxsize=200_000,
)
# Each run's earliest begin row, once read: a run's family never changes.
_families: TtlCache[tuple[str, str], BeginRow] = TtlCache(
    300, name="run_reads_families", maxsize=50_000
)
_gate_was_open = False
# The last refusal logged per cause, in monotonic seconds: one line a minute each.
_logged: dict[str, float] = {}
_LOG_EVERY_S: Final = 60.0
# How the table is stored, for Health: read at most once an hour.
_SHAPE_TTL_S: Final = 3600.0
_shape: tuple[float, str] | None = None


@dataclass(frozen=True, slots=True)
class Ident:
    """The identity columns of a row: the agent, end user and session the request read
    as, and its token's subject."""

    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    actor: str = ""


def request_run() -> str:
    """The run a request's reads and writes belong to: the run its `X-Loom-Run-Id`
    header names, else the MCP session's run; '' for none."""
    return run_context.claimed_run() or run_context.current_session_run()


def claims_of(auth: AuthInfo) -> Claims:
    """What the writer rule reads of a request's token."""
    return Claims(
        subject=str(auth.subject or ""),
        token_id=str(auth.token_id or ""),
        act=str(auth.act or ""),
        impersonated_by=str(auth.impersonated_by or ""),
        is_service_account=bool(auth.is_service_account),
        creator=str(auth.creator or ""),
        reads_as_creator=bool(auth.reads_as_creator),
        bot_flagged=bool(auth.bot_flags.narrowing()),
        person=own_namespace.person_behind(auth),
        credential_kind=str(auth.credential_kind or ""),
    )


def principal(auth: AuthInfo | None) -> Principal | None:
    """The writer of a request; None with auth off."""
    return labels.principal_of(None if auth is None else claims_of(auth))


def credential_kind(auth: AuthInfo) -> str:
    """The kind of credential a request's token is: the kind it names, else the kind its
    other claims show (`labels.writer_of`)."""
    return auth.credential_kind or labels.writer_of(claims_of(auth))[1]


def bot_family(auth: AuthInfo) -> str:
    """The run family of a request that follows the bot rules, '' for a person's: the bot
    a person entry of its label names (`namespace_labels.install`)."""
    p = principal(auth)
    return p.family if p is not None and p.rule == "bot" else ""


def working_bot(p: Principal | None) -> str:
    """The registered bot whose working namespaces a request reads in place of themselves
    (`entries_of`): its bot's name when it follows the bot rules, else ''."""
    return p.bot_name if p is not None and p.rule == "bot" else ""


def writer_key(p: Principal | None, auth: AuthInfo | None) -> str:
    """The writer identity key a request's item reads are recorded under and a write
    gathers them from: `wid:` and its writer identity, '' with auth off. A bot family only
    for a request that follows the bot rules: a person-rule principal's family is no bot
    family (a personal agent's is its own token subject), so it is keyed by its session or
    token."""
    family = p.family if p is not None and p.rule == "bot" else ""
    w = reader_identity.writer_identity(auth, bot_family=family)
    return f"{WRITER_KEY_PREFIX}{w}" if w else ""


def person_read_as(auth: AuthInfo) -> str:
    """The person a request's item reads are made as: the person a delegated or strict
    acting-for read reads as, '' for a bot reading under its own roles, else the person
    of the caller's own credential (`reader_subject`)."""
    bound = reach.current()
    if bound is not None and bound.mode in ("delegated", "strict"):
        return bound.person
    if bound is not None and bound.mode == "attribution":
        return ""
    return reader_identity.reader_subject(auth)


def items_recorded() -> bool:
    """Whether item entries are recorded: once every live replica runs
    `PER_ITEM_MIGRATION`, whose erasure steps and document purge take them."""
    return instances.every_live_replica_at(label_scope.PER_ITEM_MIGRATION)


def gate() -> Gate:
    """`open` once every live replica runs the table's migration; then `lost` when that
    stops holding (an older build serves again), and `closed` before it ever held."""
    global _gate_was_open
    if instances.every_live_replica_at(store.MIGRATION):
        _gate_was_open = True
        return "open"
    return "lost" if _gate_was_open else "closed"


def rollout_incomplete() -> OverloadedError:
    return OverloadedError(
        machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
    )


async def record_reply(
    op: Operation,
    auth: AuthInfo | None,
    org: str,
    namespace: str | None,
    served: Served,
    input_obj: Any,
    answer: Any = None,
) -> None:
    """Record the namespaces a content reply serves from before it leaves: `served`, the
    namespaces its handler noted, else the one namespace the gate addressed (`namespace`)
    for an op that serves no row of its own choosing, else the namespace of each item of
    the answer (`answer_namespaces`); and each item it serves (`items_of`). Raises
    `RunLabelUnavailableError` for a bot that can write whose record was not stored, for
    anyone whose item reads could be neither recorded nor marked lost, and the fleet
    gate's refusal while an older build serves again."""
    if auth is None or not settings.auth_actually_required() or not returns_content(op):
        return
    state = gate()
    if state == "closed":
        return
    p = principal(auth)
    if p is None or not await recorder(org, p, auth):
        return
    if state == "lost" and p.rule == "bot":
        raise rollout_incomplete()
    bound = reach.current()
    audience = bound.audience.wire() if bound is not None else ""
    ident = identity(input_obj, p)
    try:
        keys, begin_rows = await _keys(org, p, audience, ident)
    except RunReadsUnavailable as e:
        _refuse(p, "store_unavailable" if p.rule == "bot" else "store", e)
        return
    writer = writer_key(p, auth) if items_recorded() else ""
    if not (keys or writer):
        return  # no run, and no item read can be recorded
    if state == "lost":
        await _failed(org, p, keys, ident, "fleet")
        return
    names = _served_names(op, namespace, served, answer)
    # After `_served_names`, which notes the answer's shadow rows: an answer too large to
    # name may hold any item.
    serves_items = bool(writer) and (served.unknown or _may_hold_items(served))
    if not (keys or serves_items):
        return  # no run, and no item read: nothing to record
    item_keys: list[str] = []
    session_begin: list[dict[str, Any]] = []
    if serves_items:
        item_keys, session_begin = await _item_keys(org, p, keys, writer, ident)
    if served.unknown:
        await _failed(org, p, keys, ident, "served_unknown", item_keys=item_keys)
        return
    names = {naming.target_of(n) for n in names if n and n != "-"}
    if not names:
        return
    try:
        # Without a run key, only the item reads are recorded.
        entries = await entries_of(org, names, bot=working_bot(p)) if keys else []
        label_held, item_set_ids = await label_entries(org, served, namespaces=bool(keys))
        if label_held:
            entries = sorted({*entries, *label_held}, key=lambda e: (e.namespace, e.incarnation))
        items = await items_of(org, served, item_set_ids) if item_keys else set()
    except namespace_labels.LabelStateUnavailable as e:
        await _failed(org, p, keys, ident, "label_state", e, item_keys=item_keys)
        return
    rows = [*begin_rows, *session_begin]
    for key in keys:
        for entry in entries:
            if (org, key, READ, entry.namespace, entry.incarnation, audience) not in _seen:
                rows.append(
                    _row(org, key, READ, entry.namespace, entry.incarnation, audience, p, ident)
                )
    item_rows: list[dict[str, Any]] = []
    if items:
        context = (person_read_as(auth), p.delegator, audience)
        item_rows = _item_rows(org, item_keys, sorted(items), context, p, ident)
    if not rows and not item_rows:
        return
    try:
        await _store(rows, item_rows)
    except Exception as e:  # noqa: BLE001 — the record decides whether the reply may leave
        lost = item_keys if item_rows else []
        await _failed(org, p, keys, ident, "store_unavailable", e, item_keys=lost)
        return
    _remember(rows, item_rows)


def _may_hold_items(served: Served) -> bool:
    """Whether a reply may have served an item: a noted document, or a shadow row, whose
    label set may carry an item set."""
    return bool(served.items or served.label_sets or served.fallback_shadows)


def _served_names(op: Operation, namespace: str | None, served: Served, answer: Any) -> set[str]:
    """The namespaces a reply serves from: those its handler noted, else the gate's one
    namespace, else each item's of the answer, noted as a fallback whose label columns
    the record has not seen. Sets `served.unknown` for an answer too large to name."""
    names = served.namespaces or _gate_namespace(op, namespace)
    if not names and not served.unknown:
        try:
            names = answer_namespaces(answer)
        except AnswerTooLarge:
            served.unknown = True
        else:
            for n in names:
                note = served.fallback_shadows if naming.is_shadow(n) else served.fallback_targets
                note.add(n)
    return names


async def _store(rows: list[dict[str, Any]], item_rows: list[dict[str, Any]]) -> None:
    """Store a reply's namespace and item rows in one write of the memory authority."""
    if pg.enabled():
        await run_reads_pg.record(rows, item_rows)
    else:
        await store.insert([*rows, *item_rows])


def _remember(rows: list[dict[str, Any]], item_rows: list[dict[str, Any]]) -> None:
    """Note stored rows so a later reply in the window writes them again only once."""
    for r in rows:
        if r["kind"] == READ:
            _seen.put(_seen_key(r), True)
    now = time.monotonic()
    for r in item_rows:
        _items_seen.put(_item_seen_key(r), now)
    metrics.count_run_reads_recorded(len(rows) + len(item_rows))


async def recorder(org: str, p: Principal, auth: AuthInfo) -> bool:
    """Whether the request's reads are recorded: a person's always; a bot's when it can
    write, or when a companion writer writes what it reads. A read-only bot without a
    companion records nothing."""
    if p.rule == "person":
        return True
    flags = auth.bot_flags
    if flags.companion_writer:
        return True
    if flags.read_only:
        return False
    if p.act or p.impersonated_by:
        # A delegated read carries the person's roles: the bot's row says what it is.
        if not p.bot_name:
            return True
        try:
            row = await bot_flags.for_subject(org, p.bot_name)
        except Exception as e:  # noqa: BLE001 — an unread bot row records; the record then fails closed on its own write
            log.warning("bot flags of a delegated read not read: %s", type(e).__name__)
            return True
        return not (row.read_only and not row.companion_writer)
    return _may_write(auth)


def _may_write(auth: AuthInfo) -> bool:
    """Whether a bot's own token can write anywhere."""
    writer = grant_rank("writer")
    return (
        auth.has_role(Role.WRITER)
        or bool(auth.write_namespaces)
        or any(grant_rank(role) >= writer for _, role in auth.ns_roles)
    )


def _gate_namespace(op: Operation, namespace: str | None) -> set[str]:
    """The namespace the gate addressed, for an op whose handler noted nothing: it has
    told the caller, at the least, what that namespace holds or lacks."""
    if namespace in (None, "", "-") or op.row_scoped:
        return set()
    return {str(namespace)}


# The most values `answer_namespaces` reads of one answer; a larger answer counts as one
# whose namespaces are unknown. Reply budgets keep an answer far below it.
ANSWER_NODES_MAX: Final = 200_000


class AnswerTooLarge(Exception):
    """An answer holds more values than `answer_namespaces` reads."""


def answer_namespaces(answer: Any) -> set[str]:
    """The `namespace` of each item an answer holds, at any depth: the namespaces a reply
    of a multi-namespace op whose handler noted none serves from."""
    found: set[str] = set()
    stack: list[Any] = [answer]
    seen = 0
    while stack:
        node = stack.pop()
        seen += 1
        if seen > ANSWER_NODES_MAX:
            raise AnswerTooLarge
        if isinstance(node, BaseModel):
            node = dict(node.__dict__)
        if isinstance(node, Mapping):
            value = node.get("namespace")
            if isinstance(value, str) and value:
                found.add(value)
            stack.extend(
                v for v in node.values() if isinstance(v, (BaseModel, Mapping, list, tuple))
            )
        elif isinstance(node, (list, tuple)):
            stack.extend(v for v in node if isinstance(v, (BaseModel, Mapping, list, tuple)))
    return found


async def _keys(
    org: str, p: Principal, audience: str, ident: Ident
) -> tuple[list[str], list[dict[str, Any]]]:
    """The run keys a request's reads go under, and the begin row of the caller's own
    session run when it has none yet. The request's run counts only when its earliest
    begin row names the caller's family: a header alone never adds reads to another
    family's run."""
    keys: list[str] = []
    begin_rows: list[dict[str, Any]] = []
    rid = request_run()
    if rid:
        b = await family_of_run(org, rid)
        if b is not None:
            if b.family == p.family:
                keys.append(labels.run_key(rid))
        elif rid == run_context.current_session_run():
            # The transport derived the session's run from the caller's own subject.
            begin_rows.append(_row(org, labels.run_key(rid), BEGIN, "", 0, "", p, ident))
            keys.append(labels.run_key(rid))
    if p.rule == "bot" and p.token_id:
        keys.append(labels.token_run_key(p, audience))
    return keys, begin_rows


async def _item_keys(
    org: str, p: Principal, keys: Sequence[str], writer: str, ident: Ident
) -> tuple[list[str], list[dict[str, Any]]]:
    """The keys a reply's item reads go under, each once: the request's run when its reads
    go under it, the MCP session's run unless its begin row names another family (one with
    none gets the begin row returned beside), and the writer identity key `writer`."""
    rid = request_run()
    run = labels.run_key(rid) if rid else ""
    holds = [run] if run in keys else []
    begin_rows: list[dict[str, Any]] = []
    session = run_context.current_session_run()
    if session and session != rid:
        key = labels.run_key(session)
        try:
            b = await family_of_run(org, session)
        except RunReadsUnavailable:
            holds.append(key)
        else:
            if b is None:
                begin_rows.append(_row(org, key, BEGIN, "", 0, "", p, ident))
            if b is None or b.family == p.family:
                holds.append(key)
    return [k for k in dict.fromkeys((*holds, writer)) if k], begin_rows


async def entries_of(org: str, names: Iterable[str], *, bot: str = "") -> list[ServedEntry]:
    """Each of `names` (the namespaces a reply served, or those a write's label names)
    with its incarnation, and each namespace its default label names with that one's. A
    working namespace of `bot` (its `working_for` names the bot, and it has a default
    label) passes on its default label in place of itself: its rows' own labels are
    recorded beside it (`label_entries`)."""
    facts: dict[str, Any] = dict(await namespace_labels.facts(org, names))
    labelled = {k for f in facts.values() for k in f.default_label}
    wanted = labelled | {
        n for n, f in facts.items() if not (bot and bot in f.working_for and f.default_label)
    }
    if missing := labelled - set(facts):
        facts.update(await namespace_labels.facts(org, missing))
    out = {ServedEntry(n, int(facts[n].incarnation)) for n in wanted}
    return sorted(out, key=lambda e: (e.namespace, e.incarnation))


async def label_entries(
    org: str, served: Served, *, namespaces: bool = True
) -> tuple[set[ServedEntry], set[int]]:
    """What the label columns of the served rows add to the record: each entry of each
    shadow row's label set, read again for a set this process has not seen, a person
    entry at incarnation 0; the namespace part of each removal a row carries. A shadow
    noted without set ids records every set the request may read there, and a target or
    shadow noted without removals every removal of its target's summary, each counted
    (`loom.run.reads_label_fallback`). With them, the item set each of those label sets
    carries (`items_of`). With `namespaces` false, for a reply recorded under no run key,
    only the item sets: no removal is read and no fallback counted. LabelStateUnavailable
    when a set or the summary cannot be read, or a shadow row's set is not found: the
    record fails closed."""
    wanted: dict[str, set[int]] = {}
    for shadow, set_id in served.label_sets:
        wanted.setdefault(shadow, set()).add(set_id)
    for shadow in served.fallback_shadows:
        wanted.setdefault(shadow, set()).update(served.admitted.get(shadow, ()))
        if namespaces:
            metrics.count_run_reads_label_fallback("shadow")
    entries, item_sets = await _set_entries(org, wanted) if wanted else (set(), set())
    if not namespaces:
        return set(), item_sets
    out = {_served_entry(e) for e in (*served.removals, *entries)}
    for _ in served.fallback_targets:
        metrics.count_run_reads_label_fallback("target")
    # A shadow row's removals are its target's too.
    summary = served.fallback_targets | {naming.target_of(s) for s in served.fallback_shadows}
    if summary:
        held = await namespace_labels.removal_holders(org, summary)
        out |= {ServedEntry(ns, inc) for ns, inc in held}
    return out, item_sets


async def _set_entries(org: str, wanted: Mapping[str, set[int]]) -> tuple[set[str], set[int]]:
    """The entries of each `(shadow, label set ids)` of `wanted`, and the item sets those
    label sets carry: from what this process holds, then once more from the store for a
    shadow that lacks one of its ids."""
    out: set[str] = set()
    item_sets: set[int] = set()
    for attempt in (0, 1):
        try:
            sets = await namespace_labels.shadow_sets(org, wanted)
        except Exception as e:
            raise namespace_labels.LabelStateUnavailable() from e
        missing: dict[str, set[int]] = {}
        for shadow, ids in wanted.items():
            held = {s.label_set_id: s for s in sets.get(shadow, ())}
            for set_id in ids:
                if set_id in held:
                    out.update(held[set_id].entries)
                    if held[set_id].item_set_id:
                        item_sets.add(held[set_id].item_set_id)
                else:
                    missing.setdefault(shadow, set()).add(set_id)
        if not missing:
            return out, item_sets
        if attempt:
            break
        for shadow in missing:
            namespace_labels.drop_shadow_sets(org, shadow)
        wanted = missing
    raise namespace_labels.LabelStateUnavailable()


async def items_of(org: str, served: Served, item_sets: Iterable[int]) -> set[ItemRef]:
    """The items a reply serves: each mirrored document its handler noted, and each item
    of the item sets its served shadow rows' label sets carry, as the request loaded them
    to admit the rows. LabelStateUnavailable when an item set cannot be read."""
    out = set(served.items)
    if ids := sorted(set(item_sets)):
        try:
            loaded = await namespace_labels.item_sets(org, ids)
        except Exception as e:
            raise namespace_labels.LabelStateUnavailable() from e
        out.update(i for refs in loaded.values() for i in refs if i != label_scope.RETIRED_ITEM)
    return out


def _item_rows(
    org: str,
    keys: Sequence[str],
    items: Sequence[ItemRef],
    context: tuple[str, str, str],
    p: Principal,
    ident: Ident,
) -> list[dict[str, Any]]:
    """One `item` row per key and item, in the context it was read in (the person read
    as, the delegator and the audience); none for one this process stored, for the same
    end user and session, within its key's `_item_rewrite_s`."""
    person, delegator, audience = context
    now = time.monotonic()
    return [
        _row(
            org,
            key,
            ITEM,
            ref.mirror,
            0,
            audience,
            p,
            ident,
            item=ref.source_uri,
            reader_person=person,
            delegator=delegator,
        )
        for key in keys
        for ref in items
        if not _stored_lately(
            (org, key, ref.mirror, ref.source_uri, *context, ident.user_id, ident.session_id), now
        )
    ]


def _stored_lately(key: _ItemSeen, now: float) -> bool:
    """Whether this process stored the item entry `key` less than `_item_rewrite_s` of its
    run key before `now`."""
    at = _items_seen.get(key)
    return at is not None and now - at < _item_rewrite_s(key[1])


def _served_entry(entry: str) -> ServedEntry:
    """A label or removal entry (`<ns>#<inc>`) as a recorded read; a person entry whole, at
    incarnation 0."""
    if label_scope.is_person_entry(entry):
        return ServedEntry(entry, 0)
    namespace, _, incarnation = entry.rpartition("#")
    return ServedEntry(namespace, int(incarnation))


def identity(input_obj: Any, p: Principal) -> Ident:
    """The identity columns from the request, as its read receipts name them; the token's
    subject alone when the request names none."""
    from server.memory.app import read_receipts

    try:
        reader = read_receipts.request_reader(input_obj)
    except Exception as e:  # noqa: BLE001 — the subjects and the family still reach the row
        log.debug("run record identity read from the token alone: %s", type(e).__name__)
        return Ident(actor=p.subject)
    return Ident(
        agent=reader.agent or "-",
        user_id=reader.user_id or "-",
        session_id=reader.session_id or "-",
        actor=reader.actor or p.subject,
    )


def _times() -> tuple[Any, Any]:
    """A row's `first_read_at` and its whole-second `expires_at`."""
    days = timedelta(days=int(settings.run_reads_retention_days))
    return naive_utc_now_ms(), naive_utc_now().replace(microsecond=0) + days


def _row(
    org: str,
    key: str,
    kind: str,
    namespace: str,
    incarnation: int,
    audience: str,
    p: Principal,
    ident: Ident,
    *,
    item: str = "",
    reader_person: str = "",
    delegator: str = "",
) -> dict[str, Any]:
    now, expires = _times()
    return {
        "org": org,
        "run_key": key,
        "kind": kind,
        "namespace": namespace,
        "incarnation": int(incarnation),
        "audience": audience,
        "principal_set": p.principal_set,
        "family": p.family,
        "agent": ident.agent,
        "user_id": ident.user_id,
        "session_id": ident.session_id,
        "actor": ident.actor,
        "subjects": subjects_of(
            user_id=ident.user_id,
            actor=ident.actor,
            family=p.family,
            principal_set=p.principal_set,
            namespace=namespace,
            reader_person=reader_person,
            delegator=delegator,
        ),
        "first_read_at": now,
        "expires_at": expires,
        "item": item,
        "reader_person": reader_person,
        "delegator": delegator,
    }


def _seen_key(row: Mapping[str, Any]) -> tuple[str, str, str, str, int, str]:
    return (
        str(row["org"]),
        str(row["run_key"]),
        str(row["kind"]),
        str(row["namespace"]),
        int(row["incarnation"]),
        str(row["audience"]),
    )


def _item_seen_key(row: Mapping[str, Any]) -> _ItemSeen:
    return (
        str(row["org"]),
        str(row["run_key"]),
        str(row["namespace"]),
        str(row["item"]),
        str(row["reader_person"]),
        str(row["delegator"]),
        str(row["audience"]),
        str(row["user_id"]),
        str(row["session_id"]),
    )


async def _failed(
    org: str,
    p: Principal,
    keys: Sequence[str],
    ident: Ident,
    cause: str,
    error: BaseException | None = None,
    *,
    item_keys: Sequence[str] = (),
) -> None:
    """A read whose record was not stored: a bot's is refused; a person's is served, each
    of its run keys marked incomplete first and each key its item reads go under
    (`item_keys`) marked `item_incomplete`. A person whose markers fail is refused too:
    cause `items` when item reads were lost."""
    if p.rule == "bot":
        _refuse(p, cause, error)
    metrics.count_run_reads_incomplete()
    try:
        await _mark_incomplete(org, p, keys, ident, item_keys)
    except Exception as e:  # noqa: BLE001 — no write at all lands: the read is refused like a bot's
        _refuse(p, "items" if item_keys else "store", e)


async def _mark_incomplete(
    org: str, p: Principal, keys: Sequence[str], ident: Ident, item_keys: Sequence[str]
) -> None:
    """One incomplete marker per run key and one item incomplete marker per item key, a
    plain insert that needs no quorum; under the Postgres authority a repeated item marker
    moves its time forward."""
    rows = [_row(org, key, INCOMPLETE, "", 0, "", p, ident) for key in keys]
    items = [_row(org, key, ITEM_INCOMPLETE, "", 0, "", p, ident) for key in item_keys]
    if pg.enabled():
        await run_reads_pg.record(rows, items)
    elif rows or items:
        await store.insert_marker([*rows, *items])


def _refuse(p: Principal, cause: str, error: BaseException | None = None) -> None:
    """Refuse the read: nothing it served reaches the caller."""
    metrics.count_run_label_refusal(reason=cause)
    now = time.monotonic()
    if now - _logged.get(cause, -_LOG_EVERY_S) >= _LOG_EVERY_S:
        _logged[cause] = now
        log.warning(
            "run record not stored (%s), %s read refused: %s",
            cause,
            p.rule,
            type(error).__name__ if error is not None else "-",
        )
    raise RunLabelUnavailableError(RUN_LABEL_UNAVAILABLE_TEXT.format(cause=cause), cause=cause)


def _reads() -> Any:
    return run_reads_pg if pg.enabled() else store


async def family_of_run(org: str, run_id: str) -> BeginRow | None:
    """The run's earliest begin row, which names its family; None for a run with none.
    Raises `RunReadsUnavailable`."""
    key = (org, labels.run_key(run_id))
    held = _families.get(key)
    if held is not None:
        return held
    found: BeginRow | None = await _reads().begin_of(org, labels.run_key(run_id))
    if found is not None:
        _families.put(key, found)
    return found


async def begin(
    org: str, run_id: str, p: Principal, ident: Ident | None = None, *, parent: str = ""
) -> None:
    """Write the run's begin row, which names its family, and with `parent` the row that
    links it to the run it continues, in one waited insert."""
    ident = ident or Ident(actor=p.subject)
    key = labels.run_key(run_id)
    rows = [_row(org, key, BEGIN, "", 0, "", p, ident)]
    if parent:
        rows.append(_row(org, key, PARENT, labels.run_key(parent), 0, "", p, ident))
    await (run_reads_pg.insert if pg.enabled() else store.insert)(rows)


async def reads_of(
    org: str, key: str, *, chain: bool = True, extra_keys: Sequence[str] = ()
) -> RunReads:
    """A run's record: its begin row, every namespace it and the runs it continues read
    (each mirror among them with the run key that read it), each item they read, and
    whether any of them lost reads. Follows `parent` rows up to
    `PARENT_CHAIN_MAX` runs, each once. `extra_keys` (the MCP session's run, the writer
    identity key) join the first level's statement: their namespace rows join the
    entries and their item entries and item markers count. An extra key a `parent` row
    names is a run of the chain, read once; the others beside the chain neither mark the
    run incomplete, so a write from a new run is not held for them, nor make it recorded,
    so a bot whose chain read nothing is labelled from its token run. A writer identity
    key's rows and markers count only within `labels_token_run_window_s`, which the
    statements bind. Raises `RunReadsUnavailable`."""
    reads = _reads()
    since = naive_utc_now_ms() - timedelta(seconds=int(settings.labels_token_run_window_s))
    extra = [k for k in dict.fromkeys(extra_keys) if k and k != key]
    begin_row, level = await asyncio.gather(
        reads.begin_of(org, key), reads.read_level(org, [key, *extra], READS_MAX + 1, since)
    )
    chain_keys = [key]  # the run and the parents followed, which PARENT_CHAIN_MAX bounds
    followed = {key}
    entries: set[str] = set()
    audiences: set[str] = set()
    items: list[ItemEntry] = []
    mirror_reads: set[tuple[str, str]] = set()
    read_runs: set[str] = set()
    marked_runs: set[str] = set()
    items_incomplete = truncated = items_truncated = False
    while True:
        rows = [r for r in level if r["kind"] != ITEM]
        item_rows = [r for r in level if r["kind"] == ITEM]
        if len(rows) > READS_MAX:
            truncated, rows = True, rows[:READS_MAX]
        if len(item_rows) > READS_MAX:
            items_truncated, item_rows = True, item_rows[:READS_MAX]
        items.extend(_item_entry(r) for r in item_rows)
        parents: list[str] = []
        for r in rows:
            kind = str(r["kind"])
            if kind == READ:
                namespace, run_key = str(r["namespace"]), str(r["run_key"])
                entries.add(entry_text(ServedEntry(namespace, int(r["incarnation"]))))
                audiences.add(str(r["audience"]))
                read_runs.add(run_key)
                if naming.is_mirror_name(namespace):
                    mirror_reads.add((run_key, namespace))
            elif kind == INCOMPLETE:
                marked_runs.add(str(r["run_key"]))
            elif kind == ITEM_INCOMPLETE:
                items_incomplete = True
            elif kind == PARENT and (parent := str(r["namespace"])) not in followed:
                followed.add(parent)
                parents.append(parent)
        room = PARENT_CHAIN_MAX - len(chain_keys)
        if not chain or not parents or room <= 0:
            break
        parents = parents[:room]
        chain_keys += parents
        # An extra key the chain continues was read by the first level's statement.
        unread = [k for k in parents if k not in extra]
        level = await reads.read_level(org, unread, READS_MAX + 1, since) if unread else []
    keys = list(dict.fromkeys((*chain_keys, *extra)))
    # Each key holds at most one marker of each kind: incomplete and item incomplete.
    for run_key, kind in await reads.incomplete_of(org, keys, 2 * len(keys), since):
        if kind == INCOMPLETE:
            marked_runs.add(run_key)
        elif kind == ITEM_INCOMPLETE:
            items_incomplete = True
    beside = set(extra) - set(chain_keys)
    return RunReads(
        run_key=key,
        begin=begin_row,
        entries=frozenset(entries),
        audiences=frozenset(audiences),
        chain=tuple(chain_keys),
        recorded=bool(read_runs - beside),
        incomplete=bool(marked_runs - beside),
        truncated=truncated,
        items=tuple(items),
        items_incomplete=items_incomplete,
        items_truncated=items_truncated,
        mirror_reads=frozenset(mirror_reads),
    )


def _item_entry(r: Mapping[str, Any]) -> ItemEntry:
    """An `item` row of a chain read: its read time is its newest read, in naive UTC
    under either memory authority."""
    return ItemEntry(
        item=ItemRef(str(r["namespace"]), str(r["item"])),
        reader_person=str(r["reader_person"]),
        delegator=str(r["delegator"]),
        audience=str(r["audience"]),
        read_at=to_naive_utc(r["last_at"]),
        key=str(r["run_key"]),
    )


DERIVATION_UNKNOWN_TEXT: Final = (
    "derived_from_run names no run this writer may cite: none recorded in this org within "
    "run_reads_retention_days, or a run of another writer that has not registered this one "
    "as its companion writer."
)


async def cited(org: str, run_id: str, p: Principal) -> RunReads:
    """The record of the run a write cites (`derived_from_run`), with the runs it continues.
    Raises `DerivationUnknownError`, in one text for every case, for a run with no begin row
    in this org, one begun before the record's retention, and one of another family whose
    bot has not named the writer its companion writer; `RunReadsUnavailable` when the
    record cannot be read."""
    b = await family_of_run(org, run_id)
    oldest = naive_utc_now() - timedelta(days=int(settings.run_reads_retention_days))
    if b is None or to_naive_utc(b.began_at) < oldest:
        raise DerivationUnknownError(DERIVATION_UNKNOWN_TEXT)
    if b.family != p.family and not await companion_of(org, b.family, p.family):
        raise DerivationUnknownError(DERIVATION_UNKNOWN_TEXT)
    return await reads_of(org, labels.run_key(run_id), chain=True)


async def companion_of(org: str, parent_family: str, child_family: str) -> bool:
    """Whether the parent run's bot names the child's bot as its companion writer, read
    from the bot's row, never a cache."""
    p = Principal(parent_family, "", "", "bot", "registered_bot", parent_family, "", "")
    if not p.bot_name:
        return False
    row = await machines.get(p.bot_name)
    if row is None or row["org"] != org or not row.get("companion_writer"):
        return False
    return machines.subject(str(row["companion_writer"])) == child_family


async def durability_shape() -> str | None:
    """How the record is stored (`store.Shape`), read at most once an hour; `postgres`
    under the Postgres authority, None when it cannot be read."""
    global _shape
    if pg.enabled():
        return "postgres"
    now = time.monotonic()
    if _shape is not None and now - _shape[0] < _SHAPE_TTL_S:
        return _shape[1]
    try:
        found = await store.replica_shape()
    except Exception as e:  # noqa: BLE001 — Health never fails on a probe
        log.debug("run record shape not read: %s", type(e).__name__)
        return None
    _shape = (now, found)
    return found
