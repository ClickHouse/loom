"""The state a namespace erasure records before its steps run and again when it completes
(`count_readers.CountState`), and the caller's scope a receipt's counts are decided on
(`count_readers.Reader`): what lets `erasure.request`, `erasure.status` and `erasure.list`
tell an org admin the counts of a store or a step whose rows it reads
(docs/architecture/labels.md#erasure-receipts).

The state is read from the label state as the store holds it, not as one process keeps it,
and from the namespace directory, never from a row the steps count, and is kept in the
ledger row's `detail`, so a reader on any replica decides on it after the steps deleted
what it would otherwise have read. A state that cannot be read is not recorded, and a
reader whose scope cannot be read is told nothing: both withhold the counts.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime

from server.auth import authz, namespace_labels, reach, sharing
from server.auth import context as auth_context
from server.auth.directory import ClassificationUnavailable, directory, repositories_read_once
from server.auth.jwt import AuthInfo
from server.core.error_summary import error_summary
from server.core.errors import BACKEND_NOT_NOW
from server.core.naming import is_reserved_name
from server.erasure.domain import receipts
from server.erasure.domain.count_readers import COUNT_STATE, SCOPES, CountState, Reader, state_of
from server.erasure.domain.scopes import scope_namespaces

log = logging.getLogger(__name__)


def erased_names(scope_type: str, scope_value: str) -> list[str]:
    """The names a namespace or namespace-list erasure names, reserved names aside (a
    mirror's, a code store's or a shadow's: no caller names one)."""
    return [ns for ns in scope_namespaces(scope_type, scope_value) if not is_reserved_name(ns)]


async def hidden_names(org: str, names: Sequence[str]) -> tuple[str, ...]:
    """Those of `names` an org admin's own reach does not open by itself: a restricted
    namespace, a collection, a repository, or a namespace under a default label. The
    repository registry is read once for them all (`repositories_read_once`). Raises when
    the directory or the label state cannot be read."""
    if not names:
        return ()
    restricted = set(directory().restricted_code_namespaces(org))
    restricted |= set(await directory().restricted_set(org))
    labelled = await namespace_labels.labelled_names(org)
    hidden = set()
    with repositories_read_once(names):
        for ns in names:
            if sharing.is_collection(ns) or ns in restricted or ns in labelled:
                hidden.add(ns)
            elif await directory().is_repository(org, ns, self_service_off_too=True):
                hidden.add(ns)
    return tuple(sorted(hidden))


async def _read(org: str, names: Sequence[str]) -> CountState:
    """The state as the stores hold it now: the org's label state read from the store
    (`namespace_labels.may_hold_labelled_rows_now`), never this process's copy, which a
    process with no label scope loader answers as holding none."""
    return CountState(
        labels=await namespace_labels.may_hold_labelled_rows_now(org),
        hidden=await hidden_names(org, names),
    )


async def with_recorded(detail: str, org: str, scope_type: str, scope_value: str) -> str:
    """A namespace or namespace-list erasure's first ledger row `detail` with the state
    recorded under `COUNT_STATE`, read before any step runs. `detail` as it is for another
    scope, and when the state cannot be read: the receipt then tells no principal a count."""
    if scope_type not in SCOPES:
        return detail
    try:
        state = await _read(org, erased_names(scope_type, scope_value))
    except Exception as e:  # noqa: BLE001 — an erasure runs whether or not its counts can be told
        log.warning("erasure: count state of %s unread: %s", scope_type, error_summary(e))
        return detail
    return receipts.with_key(detail, COUNT_STATE, state.as_detail())


async def recorded_again(
    detail: str, org: str, scope_type: str, scope_value: str, *, completed_at: datetime
) -> str:
    """The completed row's `detail`, with the state its request recorded read again and
    joined to it (`CountState.joined`), stamped with `completed_at`: a labelled row or a
    hidden name that appeared while the steps ran is kept. A `detail` without a state keeps
    none, and one whose state cannot be read again keeps it unstamped, which tells no
    count."""
    state = state_of(detail)
    if state is None or scope_type not in SCOPES:
        return detail
    try:
        now = await _read(org, erased_names(scope_type, scope_value))
    except Exception as e:  # noqa: BLE001 — the erasure completes whether or not its counts can be told
        log.warning("erasure: count state of %s unread again: %s", scope_type, error_summary(e))
        return detail
    joined = state.joined(now, receipts.reached_stamp(completed_at))
    return receipts.with_key(detail, COUNT_STATE, joined.as_detail())


async def reader(org: str, auth: AuthInfo, state: CountState) -> Reader:
    """`auth`'s scope as a receipt of `org` whose state is `state` is decided on. It reads
    a hidden name of the state only while the name is still one (`hidden_names`) and an
    org-wide read shows it (`context.org_wide_read_shows`), or, for a collection, it reads
    the collection. A store that cannot be read reads none."""
    org_admin = authz.org_reach(auth, org) and not reach.narrowed()
    return Reader(
        org_admin=org_admin,
        platform_admin=authz.is_platform_admin(auth),
        reads_hidden=org_admin and await _reads_each(org, auth, state.hidden),
    )


async def _reads_each(org: str, auth: AuthInfo, names: Sequence[str]) -> bool:
    if not names:
        return True
    try:
        # One read of the repository registry for the names' classification and grants.
        with repositories_read_once(names):
            if set(names) - set(await hidden_names(org, names)):
                return False
            readable: set[str] = set()
            if any(sharing.is_collection(ns) for ns in names):
                readable = set(await auth_context.readable_collections(org) or ())
            gate = authz.CachedGate(auth, org, hides_answer=False)
            for ns in names:
                if sharing.is_collection(ns):
                    if ns not in readable:
                        return False
                elif await auth_context.org_wide_read_shows(gate, ns) is not True:
                    return False
    except (ClassificationUnavailable, *BACKEND_NOT_NOW):  # read as unread: no count is told
        return False
    return True


__all__ = ["erased_names", "hidden_names", "reader", "recorded_again", "with_recorded"]
