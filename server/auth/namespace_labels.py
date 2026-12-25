"""Every read of a namespace's label state: its label settings and its incarnation
(docs/architecture/labels.md).

One value per org holds every `loom.namespace_label_settings` row and every
`loom.namespace_incarnations` row, read together and kept as the grant cache keeps an org's
groups (`grant_cache.org_value` under the kind `labels`): until a change in the org moves
the watermark of that kind, or `grant_cache_ttl_seconds` passes. Both tables change rarely,
and a namespace with neither row answers the defaults. A read that fails, or that meets the
bound on the rows one org may hold, raises `LabelStateUnavailable`: a request is refused,
never served as if no namespace had a setting.

A namespace whose settings carry a default label is served only to a request that reads
every namespace the label names: the gate answers it to any other as a name that does not
exist (`filter_reach`), on every request form, and org-wide scopes leave it out
(`hidden_names`). A caller who reads them all while its audience does not is refused as
withheld for the label (`LabelWithheld`). With auth off every caller reads every namespace.
Only a build that applies the label writes one (`label_scope.LABEL_READER_MIGRATION`).

The read condition of a labelled table comes from `request_scope`, the loader boot installs
behind `label_scope.scope` (`install`): per request and per set of targets, the removal
entries whose rule lapsed and which the caller does not hold, from one cached read per org of
`loom.label_removals`, and the label sets of each target's shadow every entry of which the
request's reach holds now (`shadow_sets`). A label set that carries items is readable only
once its whole item set loads (`item_sets`) and every item's current list admits the request
(`items_admitted`). A read of the removals that fails, or that meets `label_removals_max`,
hides every row that carries a removal; a read of the label sets that fails serves no shadow
row, and an item set or a check that fails serves no row whose label carries items. Whether
an entry's rule still holds is decided from the org's grants to everyone and to the public,
its collection tree, its org-readable code and the label state (`primitives`), each read as
its own cache keeps it, so a revoke, a move or a setting change hides the rows in place
within a grant poll.

A change that would lapse removals is previewed before it is made (`lapse_preview`,
`newly_lapsing`): the entries whose rule holds now and would not after it, with their
estimated rows, per target the caller reads.

A labelled write waits for every live build to run the label-write migration
(`label_writes_ready`), and a write whose label drops a namespace for every reader of its
target waits for every build to apply removals (`removals_ready`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from server.auth import reach
from server.auth.reach import Reach
from server.core import ch, ch_params, grant_cache, label_scope, naming, pg, request_work, set_ids
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.core.label_scope import (
    AdmitContext,
    GrantChange,
    GrantFacts,
    ItemRef,
    LabelScope,
    LapseReason,
    Primitives,
    Removal,
    SummaryEntry,
)
from server.core.logging_config import log_value
from server.core.principals import EVERYONE, PUBLIC
from server.core.ttl_cache import TtlCache
from server.observability import metrics
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo, AuthorizationClaims
    from server.operations.base import Role

log = logging.getLogger(__name__)

# The grant cache watermark kind a change of label state moves.
KIND: Final = "labels"
# The grant cache watermark kind a new removal entry moves.
REMOVALS: Final = "label_removals"
# The rows of each table one org's read takes; a read that reaches it fails closed.
ROWS_MAX: Final = 10_000
# A replica's read of a namespace's label state sees every write acknowledged before it.
_READ_SETTINGS: Final = {"select_sequential_consistency": 1}


@dataclass(frozen=True, slots=True)
class NamespaceLabelFacts:
    """One namespace's label state: its incarnation (0 for a namespace never erased) and
    its label settings. `default_label` names the namespaces every row of it is labelled
    with; `working_for` the bots a working namespace works for; `declassify_role` who may
    declassify ('admin', or 'group:<id>' on a collection)."""

    incarnation: int = 0
    default_label: tuple[str, ...] = ()
    working_for: tuple[str, ...] = ()
    declassify_role: str = "admin"
    label_person_writes: bool = False
    declassify_review: bool = False


# The settings `put_settings` writes: every field but the incarnation.
SETTINGS_FIELDS: Final = tuple(
    f.name for f in fields(NamespaceLabelFacts) if f.name != "incarnation"
)
_DEFAULT: Final = NamespaceLabelFacts()


class LabelStateUnavailable(BackendUnavailableError):
    """503: the org's namespace label state could not be read, or holds more rows than one
    read takes; nothing was decided. Resend after `retry_after_s`."""

    def __init__(self, message: str = "") -> None:
        super().__init__(
            message or "The namespace label state could not be read; nothing was changed.",
            retry_after_s=5,
            reason="label_state_unavailable",
        )


class LabelWithheld(reach.AudienceWithheld):
    """The caller reads every namespace of a namespace's default label and the request's
    audience does not read one: refused as an audience cut, counted as withheld for the
    label."""

    reason = "label"


@dataclass(frozen=True, slots=True)
class _OrgState:
    facts: Mapping[str, NamespaceLabelFacts]
    labelled: frozenset[str]  # the namespaces whose settings carry a default label
    # What the lapse rule reads of them (`label_scope.Primitives`): the incarnations above
    # 0, the default labels and the working namespaces.
    incarnations: Mapping[str, int]
    default_labels: Mapping[str, tuple[str, ...]]
    working: frozenset[str]


async def facts(org: str, names: Iterable[str]) -> Mapping[str, NamespaceLabelFacts]:
    """Each of `names` answered: its stored state, or the defaults for a namespace with no
    row. Raises `LabelStateUnavailable` when the org's state cannot be read."""
    state = await _state(org)
    return {name: state.facts.get(name, _DEFAULT) for name in names}


async def hidden_names(org: str) -> list[str]:
    """The org's namespaces with a default label the current request does not hold, sorted:
    the gate reads each as missing to it (`filter_reach`). Empty with auth off. Raises
    `LabelStateUnavailable` when unread."""
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None:
        return []
    state = await _state(org)
    return [
        name
        for name in sorted(state.labelled)
        if await _holding(auth, org, state.facts[name].default_label) != "yes"
    ]


# Whether a request holds a namespace a default label names: its caller reads it and the
# request's audience does too, read through, or the audience does not.
Holding = Literal["yes", "audience", "no"]
# Whether the current request's caller reads each (org, namespace) a default label names,
# by its own check; binding a principal clears it (`context.set_current_auth`). The
# audience is asked at each check, since the gate binds it after a first check may run.
reads_memo: ContextVar[dict[tuple[str, str], bool] | None] = ContextVar(
    "loom_label_reads", default=None
)
# Set while a default label's namespaces are checked: their own default labels are not
# applied, so the namespaces a request holds stay a reach set and a cycle refuses no one.
_checking: ContextVar[bool] = ContextVar("loom_label_checking", default=False)


async def filter_reach(
    auth: AuthorizationClaims | None, org: str | None, namespace: str | None, required_role: Role
) -> None:
    """The label step of the gate (the last of `authz._check_authorized_claims`): admit a
    namespace whose settings carry a default label only when the request holds every
    namespace the label names. One its caller does not read refuses it in the words of a
    namespace that does not exist; one its caller reads and its audience does not refuses
    it as `LabelWithheld`, noted as withheld. Every role's check takes it, since a write
    shows peers. Auth off admits every namespace. One cached value per org, and one check
    of each label namespace per request."""
    if auth is None or not org or not namespace or _checking.get():
        return
    labels = (await _state(org)).facts.get(naming.target_of(namespace), _DEFAULT).default_label
    if not labels:
        return
    holding = await _holding(auth, org, labels)
    if holding == "yes":
        return
    from server.auth import authz  # authz calls this function

    words = authz._missing_words(auth, required_role, org, namespace)
    if holding == "no":
        raise PermissionError(words)
    reach.note_withheld(namespace, LabelWithheld.reason)
    raise LabelWithheld(words)


async def _holding(auth: AuthorizationClaims, org: str, labels: Iterable[str]) -> Holding:
    """`no` when the caller does not read one of `labels`, else `audience` when the
    request's audience does not read one, else `yes`. A reach that could not be verified
    holds nothing, and marks the request's answer unverified."""
    verdicts = {await _held(auth, org, k) for k in labels}
    return "no" if "no" in verdicts else "audience" if "audience" in verdicts else "yes"


async def _held(auth: AuthorizationClaims, org: str, namespace: str) -> Holding:
    """Whether the request holds `namespace`: its caller's own check at viewer, kept for
    the rest of the request when `auth` is its principal, then the audience bound now.
    The namespace's own default label is never applied."""
    from server.auth import authz
    from server.auth.fail_closed import note_answered_unverified

    reads = await _caller_reads(auth, org, namespace)
    if reads is None:
        # A namespace hidden because its grant could not be read is the server's answer.
        note_answered_unverified()
    if not reads:
        return "no"
    return "audience" if await authz.audience_withholds(org, namespace) else "yes"


async def _caller_reads(auth: AuthorizationClaims, org: str, namespace: str) -> bool | None:
    """Whether the caller reads `namespace` by its own check (None: unverified). An
    unverified answer is not kept: it is asked again, so each check it refuses is marked."""
    from server.auth import authz
    from server.auth.context import current_auth

    memo = None
    if auth is current_auth():
        memo = reads_memo.get()
        if memo is None:
            memo = {}
            reads_memo.set(memo)
        if (found := memo.get((org, namespace))) is not None:
            return found
    token = _checking.set(True)
    try:
        reads = await authz.claims_reach(auth, org, namespace)
    finally:
        _checking.reset(token)
    if memo is not None and reads is not None:
        memo[(org, namespace)] = reads
    return reads


async def label_writes_ready() -> bool:
    """Whether every live build stores a labelled write and serves it only through the
    label predicate: each runs the label-write migration (`label_scope.LABEL_MIGRATION`)."""
    from server.auth import machines

    return await machines.fleet_at_cached(label_scope.LABEL_MIGRATION)


async def removals_ready() -> bool:
    """Whether every live build applies a row's removals: each runs the migration that adds
    the label columns (`label_scope.LABEL_READER_MIGRATION`)."""
    from server.auth import machines

    return await machines.fleet_at_cached(label_scope.LABEL_READER_MIGRATION)


async def capability() -> Literal["pending", "enforced"]:
    """Whether this deployment labels a write from what its caller read: `enforced` once
    every live build stores labelled writes (`label_writes_ready`)."""
    return "enforced" if await label_writes_ready() else "pending"


async def bump_incarnation(org: str, namespace: str | Sequence[str], incarnation: int) -> None:
    """Record `incarnation` as each namespace's, as an erasure of it does: a label entry
    written under an earlier one is held by no reader. The incarnation is the row's
    version, so a rerun writes the same row and a replay of an older erasure never takes a
    newer one back."""
    names = [namespace] if isinstance(namespace, str) else list(namespace)
    if not names:
        return
    await ch.get_client().insert(
        "loom.namespace_incarnations",
        [
            {"org": org, "namespace": n, "incarnation": incarnation, "version": incarnation}
            for n in names
        ],
        settings=ch.waited_insert_settings(),
    )
    await grant_cache.changed(org, kind=KIND)


def with_settings(stored: NamespaceLabelFacts, **changes: Any) -> NamespaceLabelFacts:
    """`stored` with `changes` over it, each as stored (a list de-duplicated and sorted).
    Raises `ValueError` for a field `NamespaceLabelFacts` does not hold, and for the
    incarnation, which only an erasure writes."""
    unknown = sorted(set(changes) - set(SETTINGS_FIELDS))
    if unknown:
        raise ValueError(f"not a label setting: {', '.join(unknown)}")
    return replace(stored, **_coerced(changes))


async def put_settings(
    org: str, namespace: str, new: NamespaceLabelFacts, *, set_by: str = ""
) -> None:
    """Write `new` as the namespace's label settings, one full row (its incarnation is an
    erasure's, never written here), then move the org's watermark."""
    row = {
        "org": org,
        "namespace": namespace,
        "default_label": list(new.default_label),
        "working_for": list(new.working_for),
        "declassify_role": new.declassify_role,
        "label_person_writes": int(new.label_person_writes),
        "declassify_review": int(new.declassify_review),
        "set_by": set_by,
        "version": time.time_ns(),
    }
    await ch.get_client().insert(
        "loom.namespace_label_settings", [row], settings=ch.waited_insert_settings()
    )
    await grant_cache.changed(org, kind=KIND)


async def stored_settings(org: str, namespace: str) -> NamespaceLabelFacts:
    """The namespace's label settings as stored now, read past this process's copy with
    sequential consistency: what a change of them compares with. Raises
    `LabelStateUnavailable` when unread."""
    return (await _load(org)).facts.get(namespace, _DEFAULT)


async def _removals(org: str) -> tuple[Removal, ...]:
    """The org's removal summary as this process holds it, cleared entries included.
    Raises `LabelStateUnavailable` when it cannot be read or is past `label_removals_max`."""
    try:
        removals = await grant_cache.org_value(REMOVALS, org, _load_removals)
    except Exception as e:
        raise LabelStateUnavailable() from e
    if removals is None:
        raise LabelStateUnavailable()
    return removals


# A lapsed removal entry by (target, entry): its removal and why it lapsed.
Lapsed = dict[tuple[str, str], tuple[Removal, LapseReason]]


async def lapsed_of(org: str, removals: Iterable[Removal]) -> Lapsed:
    """The entries of `removals` not cleared that no longer hold (`label_scope.lapsed`),
    each under its own target's facts, with its removal and why it lapsed
    (`label_scope.lapse_reason`): one entry can lapse in one target, where a default label
    was narrowed, and hold in another. Raises `LabelStateUnavailable` when the label state
    cannot be read."""
    by_target: dict[str, list[Removal]] = {}
    for r in removals:
        if not r.cleared:
            by_target.setdefault(r.target, []).append(r)
    if not by_target:
        return {}
    names = {*by_target, *(r.namespace for rs in by_target.values() for r in rs)}
    p = await primitives(org, names)
    out: Lapsed = {}
    for target, rs in by_target.items():
        facts = label_scope.grant_facts(target, {r.namespace for r in rs}, p)
        gone = label_scope.lapsed(rs, facts)
        for r in rs:
            if r.entry in gone:
                out[(target, r.entry)] = (r, label_scope.lapse_reason(r, facts, p))
    return out


async def lapsed_targets(org: str) -> frozenset[str]:
    """The targets whose removal summary, as this process holds it, holds an entry that
    no longer holds (`lapsed_of`). Raises `LabelStateUnavailable` when the summary or the
    label state cannot be read."""
    return frozenset(t for t, _ in await lapsed_of(org, await _removals(org)))


async def lapses(org: str, target: str) -> dict[str, tuple[Removal, LapseReason]]:
    """The removal entries of `target` that no longer hold, by entry, each with its removal
    and why it lapsed (`lapsed_of`), from the summary this process holds. Raises
    `LabelStateUnavailable` when the summary or the label state cannot be read."""
    held = [r for r in await _removals(org) if r.target == target]
    return {entry: lapse for (_, entry), lapse in (await lapsed_of(org, held)).items()}


def _coerced(changes: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, value in changes.items():
        if name in ("default_label", "working_for"):
            out[name] = tuple(sorted({str(v) for v in value or ()}))
        elif name in ("label_person_writes", "declassify_review"):
            out[name] = bool(value)
        else:
            out[name] = str(value)
    return out


async def _state(org: str) -> _OrgState:
    state: _OrgState = await grant_cache.org_value(KIND, org, _load)
    return state


_SETTINGS_SQL: Final = """
SELECT namespace, default_label, working_for, declassify_role, label_person_writes,
       declassify_review
FROM loom.namespace_label_settings FINAL
WHERE org = {org:String}
ORDER BY namespace
LIMIT {cap:UInt64}
"""
_INCARNATIONS_SQL: Final = """
SELECT namespace, incarnation
FROM loom.namespace_incarnations FINAL
WHERE org = {org:String}
ORDER BY namespace
LIMIT {cap:UInt64}
"""


async def _load(org: str) -> _OrgState:
    """The org's label state as stored now: both tables, failing as one."""
    params = {"org": org, "cap": ROWS_MAX}
    try:
        settings_rows = await _read(_SETTINGS_SQL, params)
        incarnation_rows = await _read(_INCARNATIONS_SQL, params)
    except Exception as e:
        raise LabelStateUnavailable() from e
    for table, rows in (
        ("namespace_label_settings", settings_rows),
        ("namespace_incarnations", incarnation_rows),
    ):
        if len(rows) >= ROWS_MAX:
            log.info(
                "label state: org %s holds %d or more %s rows; refused",
                log_value(org),
                len(rows),
                table,
            )
            raise LabelStateUnavailable()
    return _state_of(settings_rows, incarnation_rows)


async def _read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return await ch.get_client().query_all(
        sql, params, settings={**_READ_SETTINGS, **ch.decision_settings()}
    )


def _state_of(
    settings_rows: Sequence[Mapping[str, Any]], incarnation_rows: Sequence[Mapping[str, Any]]
) -> _OrgState:
    out: dict[str, NamespaceLabelFacts] = {}
    for r in settings_rows:
        out[str(r["namespace"])] = NamespaceLabelFacts(
            default_label=tuple(str(n) for n in r.get("default_label") or ()),
            working_for=tuple(str(n) for n in r.get("working_for") or ()),
            declassify_role=str(r.get("declassify_role") or "admin"),
            label_person_writes=bool(r.get("label_person_writes")),
            declassify_review=bool(r.get("declassify_review")),
        )
    for r in incarnation_rows:
        name = str(r["namespace"])
        out[name] = replace(out.get(name, _DEFAULT), incarnation=int(r.get("incarnation") or 0))
    return _OrgState(
        facts=MappingProxyType(out),
        labelled=frozenset(name for name, f in out.items() if f.default_label),
        incarnations=MappingProxyType({n: f.incarnation for n, f in out.items() if f.incarnation}),
        default_labels=MappingProxyType(
            {n: f.default_label for n, f in out.items() if f.default_label}
        ),
        working=frozenset(name for name, f in out.items() if f.working_for),
    )


# --- The read condition of a labelled table ---------------------------------------------

# The scopes the current request built, by (org, targets, whether its reads may let in a
# row whose label carries items): its reads of one set of targets share one. Binding a
# principal clears it (`context.set_current_auth`).
scope_memo: ContextVar[dict[tuple[str, tuple[str, ...] | None, bool], LabelScope] | None] = (
    ContextVar("loom_label_scopes", default=None)
)


def _no_bot(auth: AuthInfo) -> str:
    return ""


# The run family of a request that follows the bot rules, '' for a person's: the bot a
# person entry's bot form admits (`label_scope.entry_admitted`). The memory plane's writer
# rule, installed at boot; until then no request reads as a bot.
_bot_of: Callable[[AuthInfo], str] = _no_bot


def install(bot_of: Callable[[AuthInfo], str] | None = None) -> None:
    """Make `request_scope` the loader of `label_scope.scope` in this process, reading a
    request's bot family with `bot_of`."""
    global _bot_of
    _bot_of = bot_of or _no_bot
    label_scope.install(request_scope)


async def request_scope(org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """The current request's scope over `targets` (sorted; None for every namespace of
    `org`): the entries of each target whose removal lapsed and which the caller does not
    hold, and the label sets of each target's shadow the request may read
    (`_with_shadows`). A request with no caller (a worker, auth off) has no reader to hide
    a row from and reads the plain filter. A read of the removals that fails hides every
    row that carries one; a grant that cannot be read raises, and the request fails. The
    shadows the scope lets in are noted on the running read (`request_work.note_admitted`),
    whose reply names their targets."""
    from server.auth import context

    if context.current_auth() is None:
        return LabelScope(targets=targets)
    memo = scope_memo.get()
    if memo is None:
        memo = {}
        scope_memo.set(memo)
    key = (org, targets, label_scope.lets_in_per_item())
    found = memo.get(key)
    if found is not None:
        request_work.note_admitted(found.shadows)
        return found
    try:
        removals = await grant_cache.org_value(REMOVALS, org, _load_removals)
    except Exception as e:  # noqa: BLE001 — an unread summary hides every row that carries a removal
        log.warning("label removals of org %s unread: %s", log_value(org), error_summary(e))
        found = LabelScope(targets=targets, summary_unread=True)
    else:
        found = await _scope(org, targets, removals)
    if targets is not None:
        found = await _with_shadows(org, found)
    memo[key] = found
    request_work.note_admitted(found.shadows)
    log.debug(
        "label scope: org %s, %s targets, %d with unheld entries, %d readable shadows, "
        "summary unread %s",
        log_value(org),
        "all" if targets is None else len(targets),
        len(found.unheld),
        len(found.shadows),
        found.summary_unread,
    )
    return found


async def _scope(
    org: str, targets: tuple[str, ...] | None, removals: tuple[Removal, ...] | None
) -> LabelScope:
    """The scope over `targets` under the org's `removals` (None: more than one read
    takes). An entry whose rule lapsed is held only by a caller the gate admits to its
    namespace now, at the incarnation the entry names; an answer the gate could not verify
    holds nothing."""
    from server.auth import authz
    from server.auth.fail_closed import note_answered_unverified

    if removals is None:
        return LabelScope(targets=targets, summary_unread=True)
    of_target: dict[str, list[Removal]] = {}
    for r in removals:
        if targets is None or r.target in targets:
            of_target.setdefault(r.target, []).append(r)
    if not of_target:
        return LabelScope(targets=targets)
    p = await primitives(org, {*of_target, *(r.namespace for e in of_target.values() for r in e)})
    reach: dict[str, bool] = {}
    unheld: dict[str, tuple[str, ...]] = {}
    for target, entries in of_target.items():
        facts = label_scope.grant_facts(target, {r.namespace for r in entries}, p)
        gone = label_scope.lapsed(entries, facts)
        left_out = set()
        for r in entries:
            if r.entry not in gone:
                continue
            if r.incarnation == facts.incarnations.get(r.namespace, 0):
                if r.namespace not in reach:
                    verdict = await authz.row_reach(org, r.namespace)
                    if verdict is None:
                        # A row hidden because the grant could not be read is the server's.
                        note_answered_unverified()
                    reach[r.namespace] = verdict is True
                if reach[r.namespace]:
                    continue
            left_out.add(r.entry)
        if left_out:
            unheld[target] = tuple(sorted(left_out))
    return LabelScope(targets=targets, unheld=unheld)


async def removal_holders(org: str, targets: Iterable[str]) -> set[tuple[str, int]]:
    """`(namespace, incarnation)` of every removal entry of `targets` in the org's summary,
    cleared ones included: what a row of them could carry. LabelStateUnavailable when the
    summary cannot be read or is past `label_removals_max`."""
    wanted = set(targets)
    return {(r.namespace, r.incarnation) for r in await _removals(org) if r.target in wanted}


# --- The label sets a shadow holds ------------------------------------------------------


class ShadowSet(NamedTuple):
    """One label set of a shadow: its id, its entries, and the item set it carries (0 for
    none) and how many items that set holds."""

    label_set_id: int
    entries: tuple[str, ...]
    item_set_id: int = 0
    item_count: int = 0


# Each shadow's label sets in id order, as `shadow_sets` read them: kept as grants are, and
# dropped in this process by the write that adds a set.
ShadowSets = tuple[ShadowSet, ...]
_shadow_sets: TtlCache[tuple[str, str], ShadowSets] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="auth.label_sets", maxsize=20_000
)
# not a setting: the label sets one read loads; past it the rest are read again each time
SETS_READ_MAX: Final = 50_000
_SETS_LOG_EVERY_S: Final = 60.0
_sets_logged = 0.0
_SETS_SQL: Final = """
SELECT namespace, label_set_id, input_namespaces, item_set_id, item_count
FROM loom.label_sets FINAL
WHERE org = {org:String} AND namespace IN {shadows:Array(String)} AND removed = 0
ORDER BY namespace, label_set_id
LIMIT {cap:UInt64}
"""
_SETS_PG: Final = """
SELECT namespace, label_set_id, input_namespaces, item_set_id, item_count
FROM loom.label_sets
WHERE org = $1 AND namespace = ANY($2::text[]) AND NOT removed
ORDER BY namespace, label_set_id
LIMIT $3
"""


# The cache kind of `review_names`: no write moves its watermark, so a label set written
# since is seen once the grant cache's TTL passes.
REVIEW: Final = "label_review"
# not a setting: the (shadow, entry) pairs one read of the org's label sets takes
REVIEW_NAMES_MAX: Final = 1_000
# Ordered, so a read past the bound keeps the same pairs on every replica. A shadow's person
# entries are one pair, the prefix alone: they name no label namespace, so however many
# people the sets name they take no other pair's place, and a shadow whose sets hold only
# them still names its target.
_PERSON: Final = label_scope.PERSON_ENTRY_PREFIX
_NAMES_SQL: Final = f"""
SELECT DISTINCT namespace,
       arrayJoin(arrayMap(e -> if(startsWith(e, '{_PERSON}'), '{_PERSON}', e), input_namespaces))
           AS entry
FROM loom.label_sets FINAL
WHERE org = {{org:String}} AND removed = 0
ORDER BY namespace, entry
LIMIT {REVIEW_NAMES_MAX + 1}
"""
_NAMES_PG: Final = f"""
SELECT DISTINCT namespace,
       CASE WHEN starts_with(e.name, '{_PERSON}') THEN '{_PERSON}' ELSE e.name END AS entry
FROM loom.label_sets, unnest(input_namespaces) AS e(name)
WHERE org = $1 AND NOT removed
ORDER BY namespace, entry
LIMIT {REVIEW_NAMES_MAX + 1}
"""


@dataclass(frozen=True, slots=True)
class ReviewNames:
    """Who may have labelled outputs to review in one org: the label namespaces its live
    label sets name (person entries left out), the targets with a shadow that holds a live
    set, and the namespaces whose settings ask for review (`declassify_review`), working
    namespaces left out. `cut`: the read of the sets stopped at its bound, so a label
    namespace or a shadowed target past it is missing."""

    label_namespaces: frozenset[str] = frozenset()
    shadowed: frozenset[str] = frozenset()
    review: frozenset[str] = frozenset()
    cut: bool = False

    @property
    def targets(self) -> frozenset[str]:
        return self.shadowed | self.review


async def review_names(org: str) -> ReviewNames:
    """The org's `ReviewNames`, kept per org until the grant cache's TTL passes. Of sets
    holding more (shadow, entry) pairs than one read takes, the first by name are kept,
    and the cut is logged and answered (`cut`). Raises `LabelStateUnavailable` when the
    label state or the sets cannot be read."""
    return await grant_cache.org_value(REVIEW, org, _load_review)


async def _load_review(org: str) -> ReviewNames:
    state = await _state(org)
    try:
        if pg.enabled():
            rows = list(await pg.fetch_rows(_NAMES_PG, org))
        else:
            with ch.query_tag("labels.review_names"), ch.sequential_reads():
                rows = await ch.get_client().query_all(
                    _NAMES_SQL, {"org": org}, settings=ch.decision_settings()
                )
    except Exception as e:
        raise LabelStateUnavailable() from e
    kept = rows[:REVIEW_NAMES_MAX]
    cut = len(rows) > REVIEW_NAMES_MAX
    if cut:
        log.warning(
            "label review names of %s: more than %d label set entries; the first kept",
            log_value(org),
            REVIEW_NAMES_MAX,
        )
    names = {
        label_scope.entry_namespace(str(r["entry"]))
        for r in kept
        if not label_scope.is_person_entry(str(r["entry"]))
    }
    return ReviewNames(
        label_namespaces=frozenset(names),
        shadowed=frozenset(naming.target_of(str(r["namespace"])) for r in kept),
        review=frozenset(
            n for n, f in state.facts.items() if f.declassify_review and not f.working_for
        ),
        cut=cut,
    )


# How a caller reaches a namespace at a role: `authz.row_reach` inside a request,
# `authz.claims_reach` over a token's claims outside one (`whoami`).
ReachAt = Callable[[str, "Role"], Awaitable[bool | None]]


async def holds_declassify_role(
    org: str, namespace: str, role: str, *, subject: str, reach: ReachAt
) -> bool:
    """Whether a caller holds `namespace`'s declassify role `role`: its admin role
    (`admin`), or membership of the group `role` names (`group:<id>`)."""
    from server.auth import authz, sharing

    if role == "admin":
        return await reach(namespace, authz.Role.ADMIN) is True
    return bool(subject) and role in await sharing.groups_of(org, subject)


async def declassifies_namespace(org: str, namespace: str, *, subject: str, reach: ReachAt) -> bool:
    """Whether a caller reads `namespace` and holds its declassify role, with no refusal:
    the one check `whoami`, the labelled lists and `governance.declassify` make. Raises
    `LabelStateUnavailable` when the org's settings cannot be read."""
    from server.auth import authz

    if await reach(namespace, authz.Role.VIEWER) is not True:
        return False
    role = (await facts(org, [namespace]))[namespace].declassify_role
    return await holds_declassify_role(org, namespace, role, subject=subject, reach=reach)


async def declassifies(auth: AuthInfo) -> bool:
    """Whether `auth` has labelled outputs to review in its org, as `whoami` answers it:
    a person who reads a label namespace a live label set names and holds its declassify
    role, or who administers, or holds the declassify role of, a target with a shadow or
    with `declassify_review`. False under the bot rules, in an org with neither, and while
    a read it needs fails (the label state, the caller's grants or groups), which is
    logged. Stops at the first hit."""
    from server.auth import authz

    org, subject = str(auth.org or ""), str(auth.subject or "")
    if not org or _bot_of(auth):
        return False

    async def reach(namespace: str, role: Role) -> bool | None:
        return await authz.claims_reach(auth, org, namespace, role)

    try:
        names = await review_names(org)
        for name in sorted(names.label_namespaces):
            if await declassifies_namespace(org, name, subject=subject, reach=reach):
                return True
        for target in sorted(names.targets):
            if await reach(target, authz.Role.ADMIN) is True:
                return True
            if await declassifies_namespace(org, target, subject=subject, reach=reach):
                return True
    except Exception as e:  # noqa: BLE001 — whoami's labelled-outputs hint never fails the call
        log.warning("whoami declassifies of %s read as false: %s", log_value(org), error_summary(e))
        return False
    return False


def drop_shadow_sets(org: str, shadow: str) -> None:
    """Forget what this process read of `shadow`'s label sets: a write just added one."""
    _shadow_sets.pop((org, shadow))


async def shadow_sets(org: str, shadows: Iterable[str]) -> dict[str, ShadowSets]:
    """Each of `shadows` with its live label sets, from this process's copy or one read of
    the shadows it lacks (sequentially consistent, or from Postgres under its authority).
    Past `SETS_READ_MAX` rows the first are answered and none is kept. Raises what the
    read raises."""
    out: dict[str, ShadowSets] = {}
    missing = []
    for shadow in dict.fromkeys(shadows):
        held = _shadow_sets.get((org, shadow))
        if held is None:
            missing.append(shadow)
        else:
            out[shadow] = held
    if not missing:
        return out
    generation = _shadow_sets.generation
    rows = await _read_sets(org, missing)
    loaded: dict[str, list[ShadowSet]] = {s: [] for s in missing}
    for r in rows[:SETS_READ_MAX]:
        loaded[str(r["namespace"])].append(
            ShadowSet(
                set_ids.u64(int(r["label_set_id"])),
                tuple(str(e) for e in r["input_namespaces"] or ()),
                set_ids.u64(int(r["item_set_id"] or 0)),
                int(r["item_count"] or 0),
            )
        )
    whole = len(rows) <= SETS_READ_MAX
    if not whole:
        _log_sets_cut(org)
    for shadow, sets in loaded.items():
        out[shadow] = tuple(sets)
        if whole:
            _shadow_sets.put((org, shadow), out[shadow], generation=generation)
    return out


async def _read_sets(org: str, shadows: list[str]) -> list[Any]:
    if pg.enabled():
        return list(await pg.fetch_rows(_SETS_PG, org, shadows, SETS_READ_MAX + 1))
    with ch.query_tag("labels.sets"), ch.sequential_reads():
        return await ch.get_client().query_all(
            _SETS_SQL,
            {"org": org, "shadows": shadows, "cap": SETS_READ_MAX + 1},
            settings=ch.decision_settings(),
        )


def _log_sets_cut(org: str) -> None:
    global _sets_logged
    now = time.monotonic()
    if now - _sets_logged >= _SETS_LOG_EVERY_S:
        _sets_logged = now
        log.info(
            "label sets: org %s holds more than %d in one read; the rest are read each time",
            log_value(org),
            SETS_READ_MAX,
        )


async def _with_shadows(org: str, scope: LabelScope) -> LabelScope:
    """`scope` with each target's shadow label sets the request may read (`shadows`), and
    under a narrowed audience those its caller reads and the audience does not
    (`withhold`). A set is readable when the request's reach holds every entry of it at the
    namespace's current incarnation (`label_scope.set_admitted`) and, for a set that
    carries items, when `_per_item_sets` reads it; such a set is also noted in `per_item`,
    and never withheld, since its check runs for the request alone. Under a `none` ceiling
    no item is checked and no such set is read. Label state that cannot be read serves no
    shadow row; the removal part of `scope` is kept."""
    targets = [t for t in scope.targets or () if not naming.is_reserved_name(t)]
    if not targets:
        return scope
    try:
        sets = await shadow_sets(org, [naming.shadow_of(t) for t in targets])
        if not any(sets.values()):
            return scope
        entries = {e for held in sets.values() for s in held for e in s.entries}
        named = {
            label_scope.entry_namespace(e) for e in entries if not label_scope.is_person_entry(e)
        }
        persons = any(label_scope.is_person_entry(e) for e in entries)
        admit, caller = await _admission(org, named, persons=persons)
    except Exception as e:  # noqa: BLE001 — unreadable label state serves no shadow row
        log.warning("label sets of org %s unread: %s", log_value(org), error_summary(e))
        return scope
    entered = {
        shadow: [s for s in held if label_scope.set_admitted(s.entries, admit)]
        for shadow, held in sets.items()
    }
    per_item = await _per_item_sets(org, entered) if label_scope.lets_in_per_item() else {}
    shadows: dict[str, tuple[int, ...]] = {}
    withhold: dict[str, tuple[int, ...]] = {}
    for shadow, held in sets.items():
        items = per_item.get(shadow, frozenset())
        readable = tuple(
            s.label_set_id for s in entered[shadow] if not s.item_set_id or s.label_set_id in items
        )
        if readable:
            shadows[shadow] = readable
        if caller is not None:
            if hidden := tuple(
                s.label_set_id
                for s in held
                if not s.item_set_id
                and s.label_set_id not in readable
                and label_scope.set_admitted(s.entries, caller)
            ):
                withhold[shadow] = hidden
    return replace(
        scope,
        shadows=shadows,
        withhold=withhold,
        allowed=scope.allowed | admit.allowed,
        org=org,
        admit=admit,
        caller_admit=caller,
        per_item=per_item,
    )


async def _per_item_sets(
    org: str, entered: Mapping[str, Sequence[ShadowSet]]
) -> dict[str, frozenset[int]]:
    """Each shadow's label sets of `entered` that carry items and that the request reads:
    of the first `SHADOW_IDS_BOUND_MAX` of a shadow's, in id order, those whose item set
    `_readable_item_sets` reads. A shadow's read binds these ids even past that bound,
    where its subquery cannot run an item's check, so the rest are refused unchecked and
    counted."""
    bound = label_scope.SHADOW_IDS_BOUND_MAX
    carried = {shadow: [s for s in held if s.item_set_id] for shadow, held in entered.items()}
    if over := sum(max(len(sets) - bound, 0) for sets in carried.values()):
        metrics.count_label_per_item_check_capped(over)
    kept = {shadow: sets[:bound] for shadow, sets in carried.items()}
    checked = await _readable_item_sets(org, [s for sets in kept.values() for s in sets])
    return {
        shadow: items
        for shadow, sets in kept.items()
        if (items := frozenset(s.label_set_id for s in sets if s.item_set_id in checked))
    }


# --- The items a label set carries ---------------------------------------------------


@dataclass(slots=True)
class ItemMemo:
    """What the current request loaded of item sets, by (org, item set id), and learned of
    items, by org: whether each item's list admits it. `loaded` counts the item rows the
    request charged to `LABEL_ITEM_ROWS_LOADED_MAX`. `lock` is held across one scope's
    bound, load and check, so tasks of the request that build scopes at once load and check
    each item once, within one bound."""

    sets: dict[tuple[str, int], tuple[ItemRef, ...]] = field(default_factory=dict)
    items: dict[str, dict[ItemRef, bool]] = field(default_factory=dict)
    loaded: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


# Binding a principal sets a new one (`context.set_current_auth`), before any task of the
# request starts, so the tasks a read fans out to share it.
items_memo: ContextVar[ItemMemo | None] = ContextVar("loom_label_items", default=None)
_ITEM_SETS_SQL: Final = """
SELECT item_set_id, groupUniqArray((mirror, source_uri)) AS items
FROM loom.label_item_sets
WHERE org = {org:String} AND item_set_id IN {ids:Array(UInt64)}
GROUP BY item_set_id
"""
_ITEM_SETS_PG: Final = """
SELECT item_set_id, mirror, source_uri
FROM loom.label_item_sets
WHERE org = $1 AND item_set_id = ANY($2::bigint[])
"""


def _memo() -> ItemMemo:
    # A principal bound without `set_current_auth` (a probe that runs as a viewer) has no
    # request memo: each call gets a new one, kept nowhere, so nothing outlives the call.
    memo = items_memo.get()
    return ItemMemo() if memo is None else memo


async def _readable_item_sets(org: str, sets: Sequence[ShadowSet]) -> frozenset[int]:
    """The item sets of `sets` the request reads: one that loads whole within the
    request's bound (`_load_item_sets`) and whose every item's list admits the request;
    only the items of whole sets are checked."""
    if not any(s.item_count > 0 for s in sets):
        return frozenset()
    memo = _memo()
    async with memo.lock:
        loaded = await _load_item_sets(org, memo, sets)
        whole = {i: items for i, items in loaded.items() if label_scope.RETIRED_ITEM not in items}
        admitted = await items_admitted(org, {i for items in whole.values() for i in items})
        return frozenset(i for i, items in whole.items() if admitted.issuperset(items))


async def load_item_sets(org: str, sets: Sequence[ShadowSet]) -> dict[int, tuple[ItemRef, ...]]:
    """The item sets of `sets` the request loads within its bound, each with its items,
    as a read loads them (`_load_item_sets`), for a caller that runs the check itself."""
    if not any(s.item_count > 0 for s in sets):
        return {}
    memo = _memo()
    async with memo.lock:
        return await _load_item_sets(org, memo, sets)


async def _load_item_sets(
    org: str, memo: ItemMemo, sets: Sequence[ShadowSet]
) -> dict[int, tuple[ItemRef, ...]]:
    """Each item set of `sets` the request loads, with its items, under `memo`'s lock. In
    the order given, a set the request has not loaded is taken when its `item_count` fits
    the item rows the request has left of `LABEL_ITEM_ROWS_LOADED_MAX`, which a load
    charges once it succeeds, and one it loaded costs nothing more. A set that does not
    fit is not loaded and its label sets are counted, and no reply says so. A set that
    loads fewer items than its label set counts carries the retired marker too, so no list
    admits it. An item set that cannot be read loads none."""
    taken: dict[int, int] = {}
    refused: set[int] = set()
    charge = 0
    for set_id, count in {s.item_set_id: s.item_count for s in sets if s.item_count > 0}.items():
        if (org, set_id) in memo.sets:
            taken[set_id] = count
        elif memo.loaded + charge + count <= label_scope.LABEL_ITEM_ROWS_LOADED_MAX:
            charge += count
            taken[set_id] = count
        else:
            refused.add(set_id)
    if refused:
        metrics.count_label_per_item_check_capped(sum(s.item_set_id in refused for s in sets))
    if not taken:
        return {}
    try:
        loaded = await item_sets(org, taken)
    except Exception as e:  # noqa: BLE001 — an unread item set serves no row that carries it
        log.warning("item sets of org %s unread: %s", log_value(org), error_summary(e))
        return {}
    memo.loaded += charge
    # A set that loads short lost an item to an erasure of its mirror; one holding the
    # retired marker lost one to a whole purge of its document, and is never read again.
    return {
        i: loaded[i] if len(loaded[i]) == count else (*loaded[i], label_scope.RETIRED_ITEM)
        for i, count in taken.items()
    }


async def item_sets(org: str, ids: Iterable[int]) -> Mapping[int, tuple[ItemRef, ...]]:
    """Each of `ids` with the items its set holds, sorted: from what the request already
    loaded, else from the store that keeps the label sets: one sequentially consistent
    statement per part of the ids that fits a form field, or one Postgres statement under
    its authority. An id no row holds answers none. Raises what the read raises."""
    memo = _memo().sets
    wanted = sorted({i for i in ids if i})
    if missing := [i for i in wanted if (org, i) not in memo]:
        loaded: dict[int, list[ItemRef]] = {i: [] for i in missing}
        for set_id, mirror, source_uri in await _read_item_sets(org, missing):
            loaded[set_id].append(ItemRef(mirror, source_uri))
        memo.update(((org, i), tuple(sorted(items))) for i, items in loaded.items())
    return {i: memo[(org, i)] for i in wanted}


async def _read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
    if pg.enabled():
        rows = await pg.fetch_rows(_ITEM_SETS_PG, org, [set_ids.pg_int64(i) for i in ids])
        return [
            (set_ids.u64(int(r["item_set_id"])), str(r["mirror"]), str(r["source_uri"]))
            for r in rows
        ]
    grouped: list[dict[str, Any]] = []
    with ch.query_tag("labels.item_sets"), ch.sequential_reads():
        for part in ch_params.chunks(ids):
            grouped += await ch.get_client().query_all(
                _ITEM_SETS_SQL, {"org": org, "ids": part}, settings=ch.decision_settings()
            )
    return [
        (int(r["item_set_id"]), str(mirror), str(source_uri))
        for r in grouped
        for mirror, source_uri in r["items"]
    ]


async def items_admitted(org: str, items: Iterable[ItemRef]) -> frozenset[ItemRef]:
    """The items of `items` whose current list admits the current request. The check the
    knowledge plane installs (`label_scope.install_item_check`) runs once for the items
    the request has not checked yet, and its answer holds for the rest of the request. No
    installed check, a check that could not verify and one that fails admit none."""
    from server.auth.fail_closed import note_answered_unverified

    wanted = set(items)
    known = _memo().items.setdefault(org, {})
    if new := sorted(wanted - known.keys()):
        found = None
        if (check := label_scope.item_check()) is not None:
            try:
                # No read the check makes loads items again: it would wait on the lock
                # `_readable_item_sets` holds around this call.
                with label_scope.per_item_ceiling("none"):
                    found = await check(org, new)
            except Exception as e:  # noqa: BLE001 — an item no check verified is read by no one
                log.warning("item check of org %s failed: %s", log_value(org), error_summary(e))
        admitted = found if found is not None else frozenset()
        known.update((i, i in admitted) for i in new)
        if found is None:
            # A row hidden because its items could not be checked is the server's answer.
            note_answered_unverified()
            metrics.count_label_per_item_checks("unverified", len(new))
        else:
            metrics.count_label_per_item_checks("admitted", sum(i in admitted for i in new))
            metrics.count_label_per_item_checks("refused", sum(i not in admitted for i in new))
    return frozenset(i for i in wanted if known.get(i))


async def _admission(
    org: str, names: set[str], *, persons: bool = False
) -> tuple[AdmitContext, AdmitContext | None]:
    """What the request holds of `names` (the namespaces label sets name), each at its
    current incarnation: those its caller reads now and, under a narrowed audience, the
    audience reads too; and the caller's alone, under one. A namespace with a default
    label is held only with every namespace the label names (`filter_reach`). A namespace
    the gate answers as missing, a reach it could not verify (counted as such) and an
    erased namespace's old incarnation are held by no request. With `persons` (a set names
    a person), each context also says whom the request reads as, its bot, its audience
    (`_person_context`) and its writer identity (`reader_identity.writer_identity`)."""
    from server.auth import authz, reader_identity
    from server.auth.context import current_auth
    from server.auth.fail_closed import note_answered_unverified

    auth = current_auth()
    state = await _state(org)
    labels = {n: state.facts[n].default_label for n in names & state.labelled}
    reads: set[str] = set()
    for name in sorted(names.union(*labels.values())):
        verdict = None if auth is None else await authz.claims_reach(auth, org, name)
        if verdict is None:
            note_answered_unverified()
        elif verdict:
            reads.add(name)

    def labelled_held(held: Iterable[str]) -> set[str]:
        """Those of `names` in `held` whose default label's namespaces are all in it."""
        within = set(held)
        return {n for n in names & within if within.issuperset(labels.get(n, ()))}

    caller = labelled_held(reads)
    known = await facts(org, caller)
    bound = reach.current()
    reader, bot, audience = (
        await _person_context(org, auth, bound) if persons and auth is not None else ("", "", "")
    )
    writer = reader_identity.writer_identity(auth, bot_family=bot) if persons else ""

    def held(names: Iterable[str], audience: str) -> AdmitContext:
        allowed = frozenset(f"{n}#{known[n].incarnation}" for n in names)
        return AdmitContext(allowed, reader=reader, bot=bot, audience=audience, writer=writer)

    if bound is None or not bound.narrowed:
        return held(caller, audience), None
    allowed = labelled_held(await reach.audience_allows(org, reads, bound.audience))
    return held(allowed, audience), held(caller, "")


async def _person_context(org: str, auth: AuthInfo, bound: Reach | None) -> tuple[str, str, str]:
    """Whom a request reads as for a person entry (its person's login handle,
    lower-cased: a person's own or personal token, a delegation's person, the person a
    strict caller acts for; '' for a bot's own token and an attribution caller), its run
    family when it follows the bot rules (`_bot_of`), and its audience, lower-cased."""
    from server.auth import aliases
    from server.auth.own_namespace import person_behind

    if auth.impersonated_by:
        reader = auth.subject if auth.bot_flags.acting_for == "strict" else ""
    else:
        reader = person_behind(auth)
    if "@" in reader:
        reader = await aliases.canonical_subject(org, reader)
    audience = bound.audience.wire() if bound is not None else ""
    return reader.lower(), _bot_of(auth), audience.lower()


async def grant_facts(org: str, target: str, names: Iterable[str]) -> GrantFacts:
    """What holds now for `target`'s removals of `names` (`label_scope.grant_facts` over
    the org's `primitives`). Raises `LabelStateUnavailable` when the label state cannot be
    read, and the grant cache's error when a grant cannot."""
    wanted = set(names)
    return label_scope.grant_facts(target, wanted, await primitives(org, {target, *wanted}))


async def primitives(org: str, names: Iterable[str]) -> Primitives:
    """The org facts the lapse rule reads for `names`, from values cached until a change
    moves their watermark: the label state (incarnations, default labels, working
    namespaces), the collection tree and the grants to everyone and to the public. A
    collection's grant counts once it is in the tree. Raises `LabelStateUnavailable` when
    the label state cannot be read, and the grant cache's error when a grant cannot."""
    from server.auth import authz, sharing
    from server.auth.directory import directory

    state = await _state(org)
    wanted = set(names)
    # The public reaches a working namespace through its default label's namespaces.
    wanted.update(n for w in wanted & state.working for n in state.default_labels.get(w, ()))
    tree = await sharing.tree(org)
    everyone = await grant_cache.grant_map(org, EVERYONE)
    public = await grant_cache.grant_map(org, PUBLIC)
    code = frozenset(n for n in wanted if directory().code_entry(org, n) is not None)
    return Primitives(
        incarnations=state.incarnations,
        everyone_direct=_granted(everyone, tree.parent),
        public_direct=_granted(public, tree.parent),
        parent=MappingProxyType(tree.parent),
        code=code,
        org_readable=frozenset(
            [n for n in code if await authz.is_org_readable_code_namespace(org, n)]
        ),
        default_label=state.default_labels,
        working_for=state.working,
    )


def _granted(grants: grant_cache.GrantMap, collections: Mapping[str, str]) -> frozenset[str]:
    """The collections of the tree `grants` holds a live grant on."""
    return frozenset(ns for ns, rank in grants.ranks.items() if rank and ns in collections)


# The least bound of one read of `entries_of` or `entries_naming`, which reads one entry
# past `label_removals_max` when that is higher; a read that meets its bound refuses
# rather than count too few.
# not a setting: a statement bound, far above the default `label_removals_max`
ENTRIES_READ_MAX: Final = 100_000
# The statements that read the entries, every column, whose target or whose removed
# namespace is one of the names asked.
_ENTRY_COLUMNS: Final = ", ".join(label_scope.SUMMARY_COLUMNS)
_ENTRIES_SQL: Final = {
    column: f"""
SELECT {_ENTRY_COLUMNS}
FROM loom.label_removals FINAL
WHERE org = {{org:String}} AND {column} IN {{names:Array(String)}}
LIMIT {{cap:UInt32}}
"""
    for column in ("namespace", "removed_namespace")
}
_ENTRIES_PG: Final = {
    column: f"""
SELECT {_ENTRY_COLUMNS}
FROM loom.label_removals
WHERE org = $1 AND {column} = ANY($2::text[])
LIMIT $3
"""
    for column in ("namespace", "removed_namespace")
}


async def entries_of(org: str, targets: Iterable[str]) -> tuple[SummaryEntry, ...]:
    """The removal entries of `targets`, every column, read past this process's copy:
    what a dry run counts, and what the label upkeep worker recounts and writes back
    whole."""
    return await _entries(org, "namespace", targets)


async def entries_naming(org: str, names: Iterable[str]) -> tuple[SummaryEntry, ...]:
    """The removal entries, of any target, that drop one of `names`, read past this
    process's copy."""
    return await _entries(org, "removed_namespace", names)


async def _entries(
    org: str, column: Literal["namespace", "removed_namespace"], names: Iterable[str]
) -> tuple[SummaryEntry, ...]:
    """Raises `LabelStateUnavailable` when the read fails or meets its bound: one entry
    past what `label_removals_max` lets the org hold, `ENTRIES_READ_MAX` at least, so a
    read refuses only where the request scope already hides every row of the org that
    carries an entry."""
    wanted = sorted(set(names))
    if not wanted:
        return ()
    cap = max(ENTRIES_READ_MAX, settings.label_removals_max + 1)
    try:
        if pg.enabled():
            rows = await pg.fetch_rows(_ENTRIES_PG[column], org, wanted, cap)
        else:
            with ch.query_tag("labels.entries"):
                rows = await ch.get_client().query_all(
                    _ENTRIES_SQL[column],
                    {"org": org, "names": wanted, "cap": cap},
                    settings={**_READ_SETTINGS, **ch.decision_settings()},
                )
    except Exception as e:
        raise LabelStateUnavailable() from e
    if len(rows) >= cap:
        log.warning(
            "label removals: a read of org %s's summary met its bound of %d entries; refused",
            log_value(org),
            cap,
        )
        raise LabelStateUnavailable()
    return tuple(label_scope.summary_entry(r) for r in rows)


async def newly_lapsing(org: str, change: GrantChange) -> dict[str, list[Removal]]:
    """The removal entries `change` would lapse, by target, cleared ones included: those
    that drop a namespace the change reaches (with every collection below it for a change
    of `everyone` or a move), and those of a target the change lets the public reach or
    whose default label it sets. Raises `LabelStateUnavailable` when the label state
    cannot be read."""
    from server.auth import sharing

    n = change.namespace
    names: set[str] = set()
    targets: set[str] = set()
    if change.kind == "default_label":
        targets = {n}
    elif (change.kind, change.subject) == ("grant", PUBLIC) or (
        change.kind == "audience" and change.audience_public
    ):
        # The public reaching a namespace reaches each working namespace labelled with it.
        state = await _state(org)
        targets = {n, *(w for w in state.working if n in state.default_labels.get(w, ()))}
    if change.kind == "move" or (change.kind, change.subject) == ("revoke", EVERYONE):
        names = (await sharing.tree(org)).with_descendants({n})
    elif change.kind in ("revoke", "audience", "org_readable"):
        names = {n}
    found = {*(await entries_naming(org, names)), *(await entries_of(org, targets))}
    if not found:
        return {}
    # A new default label's namespaces decide whether the public reaches a working target.
    asked = {*(r.namespace for r in found), *(r.target for r in found), *change.default_label}
    before = await primitives(org, asked)
    return label_scope.newly_lapsed(found, before, label_scope.with_change(before, change))


# The targets one dry run lists, at most.
# not a setting: a reply page bound
LAPSE_PREVIEW_TARGETS_MAX: Final = 200


class Withheld(NamedTuple):
    """A target a change would hide rows in: the rows its newly lapsed entries hold, as
    the summary estimates them over the target and its shadow (shadow rows the caller may
    not read included), and whether every one of those entries was counted; an entry no
    count has estimated yet adds nothing to `rows`, which is then a lower bound."""

    target: str
    rows: int
    counted: bool


async def lapse_preview(org: str, change: GrantChange) -> tuple[list[Withheld], bool]:
    """The rows `change` would hide, estimated per target from the summary, sorted by
    target, and whether the list was cut at `LAPSE_PREVIEW_TARGETS_MAX`. A target is
    listed only when it holds rows, or entries no count has estimated yet, and the caller
    reads it: one the gate refuses or cannot verify leaves no trace, its name, its count
    or its absence."""
    from server.auth import authz
    from server.operations.base import Role

    newly = await newly_lapsing(org, change)
    out: list[Withheld] = []
    for target in sorted(newly):
        # A cleared entry still lapses, and a count found it on no row.
        live = [r for r in newly[target] if not r.cleared]
        rows = sum(r.est_rows for r in live)
        counted = all(r.est_rows for r in live)
        if live and await authz.row_reach(org, target, Role.VIEWER) is True:
            out.append(Withheld(target, rows, counted))
            if len(out) > LAPSE_PREVIEW_TARGETS_MAX:
                break
    return out[:LAPSE_PREVIEW_TARGETS_MAX], len(out) > LAPSE_PREVIEW_TARGETS_MAX


_REMOVALS_SQL: Final = """
SELECT namespace, removed_namespace, incarnation, rule, est_rows, cleared
FROM loom.label_removals FINAL
WHERE org = {org:String}
ORDER BY namespace, removed_namespace, incarnation, rule
LIMIT {cap:UInt64}
"""
_REMOVALS_PG: Final = """
SELECT namespace, removed_namespace, incarnation, rule, est_rows, cleared
FROM loom.label_removals
WHERE org = $1
ORDER BY namespace, removed_namespace, incarnation, rule
LIMIT $2
"""


async def _load_removals(org: str) -> tuple[Removal, ...] | None:
    """The org's removal entries as stored now, cleared ones included (a cleared entry
    still names rows that carry it); None past `label_removals_max`, which hides every
    row that carries one."""
    cap = settings.label_removals_max + 1
    if pg.enabled():
        rows = await pg.fetch_rows(_REMOVALS_PG, org, cap)
    else:
        with ch.query_tag("labels.removals"):
            rows = await ch.get_client().query_all(
                _REMOVALS_SQL,
                {"org": org, "cap": cap},
                settings={**_READ_SETTINGS, **ch.decision_settings()},
            )
    if len(rows) >= cap:
        log.info(
            "label removals: org %s holds more than %d; every row carrying one is hidden",
            log_value(org),
            settings.label_removals_max,
        )
        return None
    return tuple(label_scope.summary_entry(r) for r in rows)
