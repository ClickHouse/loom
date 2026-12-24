"""Every read of a namespace's label state: its label settings and its incarnation
(docs/architecture/labels.md).

One value per org holds every `loom.namespace_label_settings` row, kept as the grant cache
keeps an org's groups (`grant_cache.org_value` under the kind `labels`): until a change in
the org moves the watermark of that kind, or `grant_cache_ttl_seconds` passes. Settings
change rarely, and a namespace with no row answers the defaults. The gate reads only that
value. An erasure adds a `loom.namespace_incarnations` row for good, so those rows grow with
every namespace name an org ever erased: `facts` reads the incarnations of the names it is
asked, by key. A read that fails, or an org holding more settings rows than one read takes,
raises `LabelStateUnavailable`: a request is refused, never served as if no namespace had a
setting.

This build cannot apply a default label, so the gate refuses a namespace whose settings
carry one in the words of a name the caller's claim does not cover (`filter_reach`), on
every request form and with auth off; org-wide scopes leave it out (`hidden_names`). Only a
build that applies the label writes one (`label_scope.LABEL_READER_MIGRATION`).

The read condition of a labelled table comes from `request_scope`, the loader boot installs
behind `label_scope.scope` (`install`): per request and per set of targets, the removal
entries whose rule lapsed and which the caller does not hold, from one cached read per org of
`loom.label_removals`. A read of the removals that fails, or an org that holds more than
`label_removals_max` entries, hides every row that carries a removal; a failed read is
tried again a watermark poll interval later, not on every request.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Coroutine, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from server.core import ch, grant_cache, label_scope, pg
from server.core.background import gather_or_cancel
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.core.label_scope import GrantFacts, LabelScope, Removal, RemovalRule
from server.core.logging_config import log_value
from server.core.principals import EVERYONE
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims
    from server.operations.base import Role

log = logging.getLogger(__name__)

# The grant cache watermark kind a change of label state moves.
KIND: Final = "labels"
# The grant cache watermark kind a new removal entry moves.
REMOVALS: Final = "label_removals"
# The settings rows one org's read takes; an org holding more fails closed.
# not a setting: a bound on the value each process keeps per org, not a policy
ROWS_MAX: Final = 10_000
# The names an org-level check passes: the org's own rows and every namespace.
_ORG_LEVEL: Final = frozenset({"-", "*"})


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
    """503: the org's namespace label state could not be read, or holds more settings rows
    than one read takes; nothing was decided. Resend after `retry_after_s`."""

    def __init__(self, message: str = "") -> None:
        super().__init__(
            message or "The namespace label state could not be read; nothing was changed.",
            retry_after_s=5,
            reason="label_state_unavailable",
        )


@dataclass(frozen=True, slots=True)
class _OrgState:
    # Each namespace's stored settings, at incarnation 0.
    settings: Mapping[str, NamespaceLabelFacts]
    hidden: frozenset[str]


async def facts(org: str, names: Iterable[str]) -> Mapping[str, NamespaceLabelFacts]:
    """Each of `names` answered: its stored settings and incarnation, or the defaults for a
    namespace with no row. Raises `LabelStateUnavailable` when the org's state cannot be
    read."""
    asked = list(dict.fromkeys(names))
    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (_state(org), _incarnations(org, asked))
    state: _OrgState
    incarnations: dict[str, int]
    state, incarnations = await gather_or_cancel(*reads)
    out: dict[str, NamespaceLabelFacts] = {}
    for name in asked:
        stored = state.settings.get(name, _DEFAULT)
        incarnation = incarnations.get(name, 0)
        out[name] = replace(stored, incarnation=incarnation) if incarnation else stored
    return out


async def hidden_names(org: str) -> list[str]:
    """The org's namespaces whose settings carry a default label, sorted: the gate refuses
    them to every caller. Raises `LabelStateUnavailable` when unread."""
    return sorted((await _state(org)).hidden)


async def default_label(org: str, namespace: str) -> frozenset[str]:
    """The namespaces `namespace`'s default label names, from the org's cached settings
    alone: no incarnation is read. Raises `LabelStateUnavailable` when unread."""
    return frozenset((await _state(org)).settings.get(namespace, _DEFAULT).default_label)


async def configured_names(org: str) -> list[str]:
    """The org's namespaces whose stored settings differ from the defaults, sorted. Raises
    `LabelStateUnavailable` when unread."""
    return sorted(name for name, f in (await _state(org)).settings.items() if f != _DEFAULT)


async def filter_reach(
    auth: AuthorizationClaims | None, org: str | None, namespace: str | None, required_role: Role
) -> None:
    """The label step of the gate (the last of `authz._check_authorized_claims`): refuse a
    namespace whose settings carry a default label in the words of a name the caller's
    claim does not cover, for every caller and with auth off. One cached value per org;
    never a read per namespace. An org-level check (`-`, `*`) names no namespace that
    holds a setting, so it reads nothing."""
    if not org or not namespace or namespace in _ORG_LEVEL:
        return
    if namespace not in (await _state(org)).hidden:
        return
    from server.auth import authz  # authz calls this function

    raise PermissionError(authz._missing_words(auth, required_role, org, namespace))


async def capability() -> Literal["pending", "enforced"]:
    """Whether this deployment labels a write from what its caller read: not yet."""
    return "pending"


async def bump_incarnation(org: str, namespace: str | Sequence[str], incarnation: int) -> None:
    """Record `incarnation` as each namespace's, as an erasure of it does: a label entry
    written under an earlier one is held by no reader. The incarnation is the row's
    version, so a rerun writes the same row and a replay of an older erasure never takes a
    newer one back. No cache holds it: `facts` reads it by key."""
    names = [namespace] if isinstance(namespace, str) else list(namespace)
    if not names:
        return
    rows = [
        {"org": org, "namespace": n, "incarnation": incarnation, "version": incarnation}
        for n in names
    ]
    # A quorum insert, as a removal's: a quorum the replicas cannot form is retried with the
    # active ones, and concurrent erasures never refuse each other's.
    with ch.quorum_writes():
        await ch.get_client().insert("loom.namespace_incarnations", rows)


async def put_settings(org: str, namespace: str, *, set_by: str = "", **changes: Any) -> None:
    """Write the namespace's label settings: its stored settings with `changes` over them,
    as one full row, then move the org's watermark. Raises `ValueError` for a field
    `NamespaceLabelFacts` does not hold, and for the incarnation, which only an erasure
    writes."""
    unknown = sorted(set(changes) - set(SETTINGS_FIELDS))
    if unknown:
        raise ValueError(f"not a label setting: {', '.join(unknown)}")
    new = replace((await _load(org)).settings.get(namespace, _DEFAULT), **_coerced(changes))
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
    with ch.quorum_writes():
        await ch.get_client().insert("loom.namespace_label_settings", [row])
    await grant_cache.changed(org, kind=KIND)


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
LIMIT {lim:UInt64}
"""
_INCARNATIONS_SQL: Final = """
SELECT namespace, incarnation
FROM loom.namespace_incarnations FINAL
WHERE org = {org:String} AND namespace IN {names:Array(String)}
LIMIT {lim:UInt64}
"""


async def _load(org: str) -> _OrgState:
    """The org's label settings as stored now: one more row than `ROWS_MAX` is read, so an
    org holding exactly that many is served."""
    rows = await _read(_SETTINGS_SQL, {"org": org, "lim": ROWS_MAX + 1})
    if len(rows) > ROWS_MAX:
        log.info(
            "label state: org %s holds more than %d namespace_label_settings rows; refused",
            log_value(org),
            ROWS_MAX,
        )
        raise LabelStateUnavailable()
    return _state_of(rows)


async def _incarnations(org: str, names: Sequence[str]) -> dict[str, int]:
    """The stored incarnation of each of `names` that an erasure gave one."""
    if not names:
        return {}
    rows = await _read(_INCARNATIONS_SQL, {"org": org, "names": names, "lim": len(names)})
    return {str(r["namespace"]): int(r.get("incarnation") or 0) for r in rows}


async def _read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """A read that decides access: every write acknowledged before it is seen, the query
    condition cache is off, and any failure refuses the request."""
    try:
        with ch.sequential_reads(), ch.decision_reads():
            return await ch.get_client().query_all(sql, params)
    except Exception as e:  # any failed read refuses the request (503), never serves it
        raise LabelStateUnavailable() from e


def _state_of(settings_rows: Sequence[Mapping[str, Any]]) -> _OrgState:
    out: dict[str, NamespaceLabelFacts] = {}
    for r in settings_rows:
        out[str(r["namespace"])] = NamespaceLabelFacts(
            default_label=tuple(str(n) for n in r.get("default_label") or ()),
            working_for=tuple(str(n) for n in r.get("working_for") or ()),
            declassify_role=str(r.get("declassify_role") or "admin"),
            label_person_writes=bool(r.get("label_person_writes")),
            declassify_review=bool(r.get("declassify_review")),
        )
    return _OrgState(
        settings=MappingProxyType(out),
        hidden=frozenset(name for name, f in out.items() if f.default_label),
    )


# --- The read condition of a labelled table ---------------------------------------------

# The scopes the current request built, by (org, targets), beside the principal they were
# built for: its reads of one set of targets share one. Binding a principal binds a new,
# empty one (`context.set_current_auth`), which every task the request spawns shares; a
# principal bound another way starts its own on first use.
scope_memo: ContextVar[
    tuple[object, dict[tuple[str, tuple[str, ...] | None], LabelScope]] | None
] = ContextVar("loom_label_scopes", default=None)


def install() -> None:
    """Make `request_scope` the loader of `label_scope.scope` in this process."""
    label_scope.install(request_scope)


async def request_scope(org: str, targets: tuple[str, ...] | None) -> LabelScope:
    """The current request's scope over `targets` (sorted; None for every namespace of
    `org`): the entries of each target whose removal lapsed and which the caller does not
    hold. A request with no caller (a worker, auth off) has no reader to hide a row from
    and reads the plain filter. A read of the removals that fails hides every row that
    carries one (`_removals`); a grant that cannot be read raises, and the request fails."""
    from server.auth import context

    auth = context.current_auth()
    if auth is None:
        return LabelScope(targets=targets)
    bound = scope_memo.get()
    if bound is None or bound[0] is not auth:
        bound = (auth, {})
        scope_memo.set(bound)
    memo = bound[1]
    found = memo.get((org, targets))
    if found is not None:
        return found
    found = await _scope(org, targets, await _removals(org))
    memo[(org, targets)] = found
    log.debug(
        "label scope: org %s, %s targets, %d with unheld entries, summary unread %s",
        log_value(org),
        "all" if targets is None else len(targets),
        len(found.unheld),
        found.summary_unread,
    )
    return found


# The orgs whose removals this process last failed to read, each with when (monotonic).
_unread_at: dict[str, float] = {}


async def _removals(org: str) -> tuple[Removal, ...] | None:
    """The org's removal entries, kept as `grant_cache.org_value` keeps a value; None,
    which hides every row that carries one, past `label_removals_max` or when the read
    fails. A failed read is warned of once until a read succeeds, and is tried again once
    a watermark poll interval has passed, not on every request: each request until then
    hides every row that carries an entry, with no read."""
    failed = _unread_at.get(org)
    if failed is not None and time.monotonic() - failed < settings.acl_watermark_poll_seconds:
        return None
    try:
        removals = await grant_cache.org_value(REMOVALS, org, _load_removals)
    except Exception as e:  # noqa: BLE001 — an unread summary hides every row that carries a removal
        if failed is None:
            log.warning(
                "label removals of org %s unread: every row carrying one is hidden, and"
                " document search scans every vector index namespace: %s",
                log_value(org),
                error_summary(e),
            )
        _unread_at[org] = time.monotonic()
        return None
    if _unread_at.pop(org, None) is not None:
        log.info("label removals of org %s read again", log_value(org))
    return removals


async def _scope(
    org: str, targets: tuple[str, ...] | None, removals: tuple[Removal, ...] | None
) -> LabelScope:
    """The scope over `targets` under the org's `removals` (None: they could not be read,
    or the org holds more than `label_removals_max`). An entry whose rule lapsed is held
    only by a caller the gate admits to its namespace now, at the incarnation the entry
    names; an answer the gate could not verify holds nothing."""
    from server.auth import authz
    from server.auth.fail_closed import note_answered_unverified

    if removals is None:
        return LabelScope(targets=targets, summary_unread=True)
    wanted = None if targets is None else frozenset(targets)
    of_target: dict[str, list[Removal]] = {}
    for r in removals:
        if wanted is None or r.target in wanted:
            of_target.setdefault(r.target, []).append(r)
    if not of_target:
        return LabelScope(targets=targets)
    facts_of = await _grant_facts(
        org, {target: {r.namespace for r in entries} for target, entries in of_target.items()}
    )
    reach: dict[str, bool] = {}
    unheld: dict[str, tuple[str, ...]] = {}
    for target, entries in of_target.items():
        facts = facts_of[target]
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


async def everyone_granted(org: str, names: Iterable[str]) -> tuple[frozenset[str], frozenset[str]]:
    """`_everyone_granted` of `names`, which a write's label removes under `everyone` and
    `org_readable`. Nothing reaches a target as the public, and no name is granted to the
    public: Loom serves no public reader of a labelled table. Raises
    `LabelStateUnavailable` when the collection tree or a grant cannot be read."""
    try:
        return await _everyone_granted(org, sorted(set(names)))
    except Exception as e:  # an unread grant refuses the write (503), never decides a removal
        raise LabelStateUnavailable("A grant to everyone in the org could not be read.") from e


async def _grant_facts(org: str, names_of: Mapping[str, set[str]]) -> dict[str, GrantFacts]:
    """What holds now for each target of `names_of`'s removals of its names: its default
    label, the names' incarnations, those of them granted to everyone in the org and those
    of these that are org-readable code; from one read of the label state (`facts`) and
    one of the grants to everyone for every target together."""
    every = sorted({n for names in names_of.values() for n in names})
    known = await facts(org, [*names_of, *every])
    everyone, org_readable = await _everyone_granted(org, every)
    return {
        target: GrantFacts(
            target=target,
            default_label=frozenset(known[target].default_label),
            incarnations=MappingProxyType({n: known[n].incarnation for n in sorted(names)}),
            granted_everyone=everyone & names,
            org_readable=org_readable & names,
        )
        for target, names in names_of.items()
    }


async def _everyone_granted(
    org: str, names: Sequence[str]
) -> tuple[frozenset[str], frozenset[str]]:
    """Those of `names` every member of the org reads (a collection the tree grants to
    everyone, or org-readable code), and those of them that are org-readable code."""
    from server.auth import authz, sharing

    collections: set[str] = set()
    if any(sharing.is_collection(n) for n in names):
        collections = await sharing.audience_collections(org, [EVERYONE])
    code = frozenset(
        [
            n
            for n in names
            if n not in collections and await authz.is_org_readable_code_namespace(org, n)
        ]
    )
    return frozenset(collections.intersection(names)) | code, code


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
        with ch.query_tag("labels.removals"), ch.sequential_reads(), ch.decision_reads():
            rows = await ch.get_client().query_all(_REMOVALS_SQL, {"org": org, "cap": cap})
    if len(rows) >= cap:
        log.info(
            "label removals: org %s holds more than %d; every row carrying one is hidden,"
            " and document search scans every vector index namespace",
            log_value(org),
            settings.label_removals_max,
        )
        return None
    return tuple(
        Removal(
            target=str(r["namespace"]),
            namespace=str(r["removed_namespace"]),
            incarnation=int(r["incarnation"]),
            rule=cast("RemovalRule", str(r["rule"])),
            est_rows=int(r.get("est_rows") or 0),
            cleared=bool(r.get("cleared")),
        )
        for r in rows
    )
