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
"""

from __future__ import annotations

import logging
import time
from collections.abc import Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

from server.core import ch, grant_cache
from server.core.background import gather_or_cancel
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims
    from server.operations.base import Role

log = logging.getLogger(__name__)

# The grant cache watermark kind a change of label state moves.
KIND: Final = "labels"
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
