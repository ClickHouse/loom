"""`entity.decide` and `entity.history` on entity addresses: a namespace admin decides that a
name-only mention and a record, or two records, are the same entity (`same`, with the
address that stays shown) or not (`different`), or revokes such a decision; and the
decisions and suggestions of one address are listed
(docs/architecture/entity-identity.md#decisions-on-entity-addresses).

A decision names its two ends only. Whether an address names a record is read in the
request's namespace alone, where the transport checked the caller's admin role: an
address naming a record of another namespace is treated as one naming none.

A dry run, the default, lists the mention links the decision resolves differently, each as
the links read resolves it now and as it would after the commit (`entity_read.preview_links`),
so the preview and the read after the commit are one code path.

A commit writes, in this order and each fatal: the audit row, the namespace's identity key
(a read on any replica that starts after the answer reads decisions sequentially), the
decision row, then for a `same` on a name-only mention its alias, owned by the decision,
and the pair's suggestion row as settled. The id is deterministic
(`entity_identity.decision_id`): a retry finds the decision row and writes the alias and
the suggestion row again, which writes nothing once they are there. A revoke writes a new
version of the decision row, tombstones its alias and opens its suggestion again. Nothing
is decided before every replica holds the pairs table and writes links.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from typing import Any, Final

from server.auth.authz import row_reach
from server.auth.fail_closed import note_answered_unverified
from server.core import cursor_envelope, namespace_write_marks
from server.core.ch import sequential_reads, statement_timeout
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import NotFoundError, PreconditionFailedError, ValidationError
from server.core.instances import fleet_at_cached
from server.identity.app.namespace_ontology import load_entity_kinds
from server.knowledge.api.models_links import EntityResolution
from server.knowledge.app import entity_link_reads, item_links_read, item_links_write
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import AliasAssertion, AliasReason, Writer
from server.memory.api.models_entity import (
    EntityDecideInput,
    EntityDecideOutput,
    EntityHistoryInput,
    EntityHistoryOutput,
    ReResolved,
)
from server.memory.app import entity_read
from server.memory.app import identity as identity_app
from server.memory.app.entity_decide_commit import DECIDE_INSERT_S, audit_first, landed
from server.memory.app.entity_read import AssumedDecision, MentionRef, Resolution
from server.memory.app.entity_suggestions import (
    PairKey,
    address_decision_view,
    decisions_in_force,
    suggested_pairs,
)
from server.memory.app.provenance import label_actor
from server.memory.domain import entity_history_cursor as history_cursor
from server.memory.domain.entity_identity import decision_id
from server.memory.domain.entity_kinds import (
    ENTITY_PAIRS_MIGRATION,
    EntityRecord,
    names_entity_address,
    pair_ends,
    parse_address,
)
from server.memory.domain.entity_suggest import PairRow
from server.memory.domain.provenance import source_class_for
from server.memory.store import entity_pairs
from server.memory.store import entity_records as records_store
from server.observability import degradations, metrics
from server.observability.budget_shape import note_budget_shape
from server.operations.base import Role
from server.settings import settings

# The writer of a decision's alias rows and of the suggestion rows it settles: a process,
# so no user erasure has a principal to scrub from them; the decision row keeps the
# person's.
DECISION_WRITER: Final = Writer(actor="process:entity-decision", source_class="derived")
_ALIAS_REASONS: Final = frozenset({AliasReason.LOOKUP_FORM.value})
RE_RESOLVED_SHOWN: Final = 50  # not a setting: the re-resolved mentions an answer lists
# not a setting: the mention rows a dry run reads; one past the count it answers exactly
MENTIONS_READ: Final = 1_001
# The budget shape of a call on entity addresses (`OP_SHAPE_BUDGETS_P99_MS`): its reads are
# not the name branch's.
ADDRESSES_SHAPE: Final = "addresses"
# The filters an address's history takes besides the address.
_HISTORY_FILTERS: Final = (
    "prefix",
    "decided_by",
    "gate_reason",
    "exclude_restored",
    "exclude_decided",
    "only",
)


def addressed(input: EntityDecideInput) -> bool:
    """Whether the request decides on entity addresses: refused when one of `entity` and
    `other` is an address and the other a name, and for `not_entity`, which applies to
    names."""
    named = {
        f: names_entity_address(v)
        for f, v in (("entity", input.entity), ("other", input.other))
        if v.strip()
    }
    if not any(named.values()):
        return False
    if not all(named.values()):
        raise ValidationError(
            "entity and other must both be entity addresses or both be names",
            reason="address_and_name",
            field=next(f for f, is_address in named.items() if not is_address),
        )
    if input.decision == "not_entity":
        raise ValidationError(
            "not_entity applies to names; to keep two entity addresses apart, decide different",
            reason="decision_not_allowed",
            field="decision",
        )
    return True


async def by_decision_id(input: EntityDecideInput) -> PairRow | None:
    """The namespace's decision on entity addresses a revoke's `decision_id` names; None
    when it names none, so the revoke is the name branch's."""
    try:
        asked = str(uuid.UUID(input.decision_id or ""))
    except ValueError:
        return None
    with sequential_reads():
        return await entity_pairs.by_decision_id(input.org, input.namespace, asked)


async def decide_on_addresses(input: EntityDecideInput) -> EntityDecideOutput:
    """`entity.decide` on two entity addresses, once `addressed` and the shared field rules
    passed."""
    note_budget_shape(ADDRESSES_SHAPE)
    if input.decision == "revoke" and not input.other.strip():
        raise ValidationError(
            "a revoke by entity addresses names both; send other, or decision_id",
            reason="field_missing",
            field="other",
        )
    kind, left, right = _pair(input)
    await _gates()
    if input.decision != "revoke":
        return await _decide(input, kind, left, right)
    rows = await _pair_rows(input.org, input.namespace, kind, left, right)
    decisions = [r for r in rows if r.decision_id]
    in_force = [r for r in decisions if r.in_force]
    if in_force:
        target = max(in_force, key=lambda r: (r.decided_at or r.opened_at, r.decision_id))
    elif decisions:
        target = max(decisions, key=lambda r: (r.revoked_at or r.opened_at, r.version))
    else:
        raise NotFoundError("no decision on these entity addresses")
    return await _revoke(input, target, rows)


async def revoke_address_decision(input: EntityDecideInput, target: PairRow) -> EntityDecideOutput:
    """Revoke the decision on entity addresses `target`, which the revoke's `decision_id`
    names."""
    note_budget_shape(ADDRESSES_SHAPE)
    await _gates()
    rows = await _pair_rows(input.org, input.namespace, target.kind, target.left, target.right)
    return await _revoke(input, target, rows)


def _pair(input: EntityDecideInput) -> tuple[str, str, str]:
    """The kind and the canonical ends, lesser first, of the request's two addresses."""
    kinds = []
    for field in ("entity", "other"):
        ref = parse_address(getattr(input, field))
        if ref is None:
            raise ValidationError(
                f"{field} is not an entity address", reason="address_invalid", field=field
            )
        kinds.append(ref.kind)
    if kinds[0] != kinds[1]:
        raise ValidationError(
            "entity and other must be addresses of one kind", reason="kind_mismatch", field="other"
        )
    left, right = pair_ends(input.entity, input.other)
    if left == right:
        raise _pair_invalid()
    return kinds[0], left, right


def _pair_invalid() -> ValidationError:
    return ValidationError(
        "a decision joins a name-only mention to a record, or two records",
        reason="pair_invalid",
        field="other",
    )


async def _gates() -> None:
    """503 `rollout_incomplete` until every live replica reads decisions on entity
    addresses and writes links, which a decision's alias needs."""
    if not await fleet_at_cached(ENTITY_PAIRS_MIGRATION) or not await item_links_write.links_open():
        raise item_links_write.not_ready()


async def _records(
    org: str, namespace: str, kind: str, ends: Sequence[str]
) -> dict[str, EntityRecord]:
    """Each of `ends` that names a live or in-window record of the namespace -> it."""
    keys = [ref.key for a in ends if (ref := parse_address(a)) is not None]
    with sequential_reads():
        found = await records_store.by_keys(
            org,
            [namespace],
            kind,
            keys,
            history_days=settings.knowledge_entity_catalog_history_days,
        )
    return {r.address: r for r in found if r.address in ends}


async def _pair_rows(org: str, namespace: str, kind: str, left: str, right: str) -> list[PairRow]:
    """The suggestion row and every decision of the pair, with their principals: one read
    by the pair's key."""
    with sequential_reads():
        return await entity_pairs.pair_rows(org, namespace, kind, left, right)


def _kept(input: EntityDecideInput, records: Mapping[str, EntityRecord], pair_kind: str) -> str:
    """The address a `same` shows: the record of a name-only mention and a record, or the
    one `keep` names of two records (`other` by default); '' for `different`."""
    if input.decision != "same":
        return ""
    chosen = None if input.keep is None else canonical(getattr(input, input.keep))
    if pair_kind == "mention_record":
        [record_address] = records
        if chosen not in (None, record_address):
            raise ValidationError("keep must name the record", reason="keep_invalid", field="keep")
        return record_address
    return chosen or canonical(input.other)


def _blocked(rows: Sequence[PairRow]) -> PreconditionFailedError:
    ids = ", ".join(r.decision_id for r in rows)
    kinds = " and ".join(sorted({r.state for r in rows}))
    return PreconditionFailedError(
        f"a {kinds} decision is in force on this pair; revoke {ids} first "
        "(decision: revoke, decision_id)",
        reason="blocking_decisions",
        blocking_decisions=[
            {
                "decision_id": r.decision_id,
                "decision": r.state,
                "names": [r.left, r.right],
                "actor": r.actor,
                "decided_at": (r.decided_at or r.opened_at).isoformat(),
                "reason": r.reason,
            }
            for r in rows
        ],
    )


async def _decide(input: EntityDecideInput, kind: str, left: str, right: str) -> EntityDecideOutput:
    org, ns, decision = input.org, input.namespace, input.decision
    if kind not in await load_entity_kinds(org, ns):
        raise ValidationError(
            f"{kind} is not an entity kind of this namespace", reason="kind_unknown", field="entity"
        )
    records = await _records(org, ns, kind, [left, right])
    if not records:
        raise _pair_invalid()
    pair_kind = "record_record" if len(records) == 2 else "mention_record"
    kept = _kept(input, records, pair_kind)
    answer = EntityDecideOutput(dry_run=input.dry_run)
    if input.allow_unknown:
        answer.warnings.append("allow_unknown_ignored")
    if input.allow_identifier_mismatch:
        answer.warnings.append("allow_identifier_mismatch_ignored")
    rows = await _pair_rows(org, ns, kind, left, right)
    suggestion = next((r for r in rows if not r.decision_id), None)
    in_force = [r for r in rows if r.in_force]
    repeat = next((r for r in in_force if r.state == decision and r.keep == kept), None)
    if repeat is not None:
        # A call that failed after its decision row landed answered `outcome_unknown`:
        # its retry writes the alias and the suggestion row the decision still needs.
        answer.decision_id = repeat.decision_id
        answer.address_decision = address_decision_view(repeat)
        if not input.dry_run and await _write(org, ns, [], repeat, suggestion):
            metrics.record_entity_suggestions("decided", 1)
        answer.next = (
            f"already in force as {repeat.decision_id}; revoke with decision_id "
            f"{repeat.decision_id}"
        )
        return answer
    if in_force:
        raise _blocked(in_force)
    n = 1 + sum(
        1
        for r in rows
        if r.decision_id and not r.in_force and (r.state, r.keep) == (decision, kept)
    )
    made_id = decision_id(org, ns, decision, [left, right], kept, n)
    row = entity_pairs.decision_row(
        org,
        ns,
        kind=kind,
        left=left,
        right=right,
        decision_id=made_id,
        pair_kind=pair_kind,
        decision=decision,
        keep=kept,
        reason=input.reason.strip(),
        actor=label_actor(),
        source_class=source_class_for(default="asserted"),
        person_keys=[k for r in records.values() for k in r.person_keys],
        decided_at=naive_utc_now_ms(),
        version=time.time_ns(),
    )
    made = entity_pairs.as_read(row)
    affected = await _affected(org, ns, made, records)
    (
        answer.re_resolved,
        answer.re_resolved_total,
        answer.re_resolved_capped,
    ) = await dry_run_mentions(org, ns, AssumedDecision(made, suggestion=suggestion), affected)
    if input.dry_run:
        answer.next = "nothing written; send dry_run: false with a reason to record it"
        return answer
    await audit_first(input, decision_id=made_id, pair_kind=pair_kind)
    if await _write(org, ns, [row], made, suggestion):
        metrics.record_entity_suggestions("decided", 1)
    answer.applied = True
    answer.decision_id = made_id
    answer.address_decision = address_decision_view(made)
    answer.next = f"Mentions re-resolve on the next read; revoke with decision_id {made_id}."
    return answer


async def _revoke(
    input: EntityDecideInput, target: PairRow, rows: Sequence[PairRow]
) -> EntityDecideOutput:
    """Revoke the decision `target`, `rows` its pair's rows. A decision already revoked
    writes its alias tombstone and its suggestion row again, which writes nothing once
    they are there. The suggestion opens again only while no other decision holds the
    pair: a stale revoke of a decision another one replaced leaves it settled."""
    org, ns = input.org, input.namespace
    held = any(r.in_force and r.decision_id != target.decision_id for r in rows)
    suggestion = None if held else next((r for r in rows if not r.decision_id), None)
    answer = EntityDecideOutput(
        dry_run=input.dry_run,
        decision_id=target.decision_id,
        address_decision=address_decision_view(target),
    )
    if target.revoked_at is not None:
        if not input.dry_run and await _write(org, ns, [], target, suggestion, revoked=True):
            metrics.record_entity_suggestions("reopened", 1)
        answer.next = f"already revoked on {target.revoked_at:%Y-%m-%d}; nothing to revoke"
        return answer
    affected = await _affected(org, ns, target)
    (
        answer.re_resolved,
        answer.re_resolved_total,
        answer.re_resolved_capped,
    ) = await dry_run_mentions(
        org, ns, AssumedDecision(target, revoked=True, suggestion=suggestion), affected
    )
    if input.dry_run:
        answer.next = "nothing written; send dry_run: false with a reason to revoke it"
        return answer
    await audit_first(input, decision_id=target.decision_id, pair_kind=target.pair_kind)
    row = entity_pairs.revoked_row(
        org,
        target,
        at=naive_utc_now_ms(),
        by=label_actor(),
        reason=input.reason.strip(),
        version=max(time.time_ns(), target.version + 1),
    )
    if await _write(org, ns, [row], target, suggestion, revoked=True):
        metrics.record_entity_suggestions("reopened", 1)
    answer.applied = True
    answer.address_decision = address_decision_view(entity_pairs.as_read(row))
    answer.next = f"revoked {target.decision_id}; mentions re-resolve on the next read"
    return answer


async def _write(
    org: str,
    namespace: str,
    rows: Sequence[dict[str, Any]],
    decision: PairRow,
    suggestion: PairRow | None,
    *,
    revoked: bool = False,
) -> bool:
    """The namespace's identity key, the decision row's new version `rows` (none when a
    retry writes what a landed one still needs), then `_settle`: True when the suggestion
    row moved. Each statement after the key is bounded by `DECIDE_INSERT_S`, so its rows
    land inside the read-your-writes window the key opened. Any failure answers 503 with
    `outcome_unknown`."""

    async def write() -> bool:
        await namespace_write_marks.land_identity_key(org, namespace)
        with statement_timeout(DECIDE_INSERT_S):
            if rows:
                await entity_pairs.insert(rows)
            return await _settle(org, namespace, decision, suggestion, revoked=revoked)

    return await landed(write)


async def _settle(
    org: str,
    namespace: str,
    decision: PairRow,
    suggestion: PairRow | None,
    *,
    revoked: bool = False,
) -> bool:
    """A decision's alias, then its pair's suggestion row as `decided` (as `open` again when
    `revoked`): True when the suggestion row moved. The alias write is a diff, so writing a
    live alias again, or a tombstone that is there, writes nothing."""
    if decision.state == "same" and decision.pair_kind == "mention_record":
        assumed = AssumedDecision(decision, revoked=revoked)
        alias = assumed.alias(org)
        owned = (
            [AliasAssertion(alias.alias_address, alias.canonical_address, AliasReason.LOOKUP_FORM)]
            if alias is not None
            else []
        )
        await item_links_write.assert_aliases(
            org,
            namespace,
            {assumed.owner: owned},
            writer=DECISION_WRITER,
            reasons=_ALIAS_REASONS,
        )
    state = "open" if revoked else "decided"
    if (
        suggestion is None
        or suggestion.state == state
        or (revoked and suggestion.state != "decided")
    ):
        return False
    await entity_pairs.insert(
        [
            entity_pairs.restated_row(
                org,
                suggestion,
                state=state,
                reason="",
                version=max(time.time_ns(), suggestion.version + 1),
                actor=DECISION_WRITER.actor,
                source_class=DECISION_WRITER.source_class,
            )
        ]
    )
    return True


async def _affected(
    org: str,
    namespace: str,
    decision: PairRow,
    records: Mapping[str, EntityRecord] | None = None,
) -> list[str]:
    """The entity addresses whose mentions a decision may resolve again: a name-only
    mention's own (`records`: the pair's, read when not given); for two records, their
    addresses and the live aliases they own."""
    if decision.pair_kind == "mention_record":
        if records is None:
            records = await _records(org, namespace, decision.kind, list(decision.ends))
        return [a for a in decision.ends if a not in records] or list(decision.ends)
    owned = await entity_link_reads.owned_alias_addresses(org, namespace, list(decision.ends))
    return sorted({*decision.ends, *(a for held in owned.values() for a in held)})


def _wire(r: Resolution) -> EntityResolution:
    return EntityResolution(
        targets=list(r.targets), strength=r.strength, outcome=r.outcome, rule=r.rule
    )


async def dry_run_mentions(
    org: str, namespace: str, change: AssumedDecision, affected: Sequence[str]
) -> tuple[list[ReResolved], int, bool]:
    """The mention links of `affected` the caller may read that `change` resolves
    differently, each resolved now and with it (at most RE_RESOLVED_SHOWN), named as the
    links read names its item; how many of the first MENTIONS_READ rows read are such
    links; and whether the read was full of links the caller may read, so more may
    follow. The read takes the caller's label condition over the namespaces its links
    read reads (`LinkScope.label_targets`), so a mention of a namespace or a label set it
    cannot read neither fills the read nor moves the count; the links read's visibility
    check filters the rest, and a full read holding a link it drops is not capped, so a
    set flag tells nothing of links the caller cannot read. An unset one may follow from
    such a link: a mirrored copy the caller's check refuses still takes a place in the
    read. A labelled item is shown under its target to a reader of its label set, and
    the row of each mentioning item it read that the caller may read is noted on the
    run's record of the caller's reads (`item_links_read.note_served`)."""
    if not affected:
        return [], 0, False
    scope = await item_links_read.scope_for(org, namespace)
    keys = {key(org, a): a for a in affected}
    ends, served = await entity_link_reads.mention_ends(
        org, list(keys), scope.label_targets(), limit=MENTIONS_READ
    )
    heads = await item_links_read.head_rows(org, {(e.namespace, e.owner_uri) for e in ends})
    seen = await item_links_read.visible(org, scope, owners=heads.values())
    shown = [e for e in ends if (e.namespace, e.owner_uri) in seen]
    links = [MentionRef(keys[e.end_key], e.namespace, e.owner_uri) for e in shown]
    moved = [
        (e, now, then)
        for e, (now, then) in zip(
            shown, await entity_read.preview_links(org, links, change), strict=True
        )
        if now != then
    ]
    # The count and the cap flag draw on every mention shown, listed or not.
    item_links_read.note_served(
        item_links_read.served_row(scope, heads[(e.namespace, e.owner_uri)]) for e in shown
    )
    listed = []
    for e, now, then in moved[:RE_RESOLVED_SHOWN]:
        ns, item = item_links_read.shown_item(scope, heads[(e.namespace, e.owner_uri)])
        listed.append(
            ReResolved(
                item=item,
                namespace=ns,
                address=keys[e.end_key],
                before=_wire(now),
                after=_wire(then),
            )
        )
    # Full, and each row read names an item the caller may read.
    capped = served >= MENTIONS_READ and len(shown) == len(ends)
    return listed, min(len(moved), MENTIONS_READ - 1), capped


async def history_for_address(input: EntityHistoryInput) -> EntityHistoryOutput:
    """`entity.history` of one entity address: a page of its decisions, newest first, and
    to a namespace admin, on the first page, at most `limit` of the suggestions naming it,
    the open ones first. It takes no other filter but `include_revoked`, `limit` and
    `cursor`."""
    note_budget_shape(ADDRESSES_SHAPE)
    for field in _HISTORY_FILTERS:
        if getattr(input, field) not in (None, False):
            raise ValidationError(
                f"{field} applies to names; an entity address takes include_revoked, limit "
                "and cursor",
                reason="field_not_allowed",
                field=field,
            )
    ref = parse_address(input.entity or "")
    if ref is None:
        raise ValidationError(
            "entity is not an entity address", reason="address_invalid", field="entity"
        )
    org, ns, address = input.org, input.namespace, canonical(input.entity or "")
    digest = cursor_envelope.filters_digest(
        {
            "org": org,
            "namespace": ns,
            "entity": address,
            "include_revoked": input.include_revoked,
        }
    )
    after = history_cursor.decode(input.cursor, digest, by_entity=True) if input.cursor else {}
    before = after.get("decisions")
    admin = False
    if not input.cursor:  # only the first page carries suggestions
        reach = await row_reach(org, ns, Role.ADMIN)
        if reach is None:  # unread: leave them out and mark the request the server's
            note_answered_unverified()
            degradations.partial("identity", "address_suggestions_unverified")
        admin = reach is True
    suggestions: list[PairRow] = []
    decided: dict[PairKey, PairRow] = {}
    fresh = await identity_app.decisions_in_window(org, ns)
    with sequential_reads() if fresh else nullcontext():
        history = entity_pairs.history_rows(
            org,
            ns,
            ref.kind,
            address,
            include_revoked=input.include_revoked,
            before=(int(before[0]), str(before[1])) if before else None,
            limit=input.limit + 1,
        )
        if admin:
            rows, suggestions = await asyncio.gather(
                history,
                entity_pairs.suggestions_naming(org, ns, ref.kind, address, limit=input.limit),
            )
            decided = await decisions_in_force(
                org, ns, [r for r in suggestions if r.state != "dropped"]
            )
        else:
            rows = await history
    page = rows[: input.limit]
    out = EntityHistoryOutput(address_decisions=[address_decision_view(r) for r in page])
    if len(rows) > input.limit:
        out.next_cursor = history_cursor.encode(
            {
                "decisions": (
                    history_cursor.decided_ms(page[-1].decided_at or page[-1].opened_at),
                    page[-1].decision_id,
                )
            },
            digest,
        )
    if admin:
        out.address_suggestions = await suggested_pairs(org, ns, suggestions, decided)
    return out


__all__ = [
    "ADDRESSES_SHAPE",
    "DECISION_WRITER",
    "addressed",
    "by_decision_id",
    "decide_on_addresses",
    "dry_run_mentions",
    "history_for_address",
    "revoke_address_decision",
]
