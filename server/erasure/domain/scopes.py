"""The scope values of erasure requests as `loom.erasure_requests` holds them, and the
placeholder a user erasure writes over what it scrubs.

Pure and I/O-free: the erasure plane validates and runs its sagas by them, and a plane
that waits for an erasure's scope judges by `may_cover` whether an unfinished erasure may
reach the namespace its work touches.
"""

from __future__ import annotations

import json
from typing import Any

from server.core.naming import is_reserved_name

# What a user erasure writes in place of the identifiers it scrubs (a user id, a memory
# key, a usage label's principal and run). A client may name a run so too; the run form
# of `run.retract_credit` answers that run as not found.
ERASED = "<erased>"


def parse_namespace_list(scope_value: str) -> list[str]:
    """The namespaces of a `namespace_list` scope: a JSON array of strings or
    an object with a `namespaces` array. Duplicates fold; order is kept."""
    try:
        parsed = json.loads(scope_value or "")
    except json.JSONDecodeError as e:
        raise ValueError(f"not JSON ({e.msg})") from None
    raw = parsed.get("namespaces") if isinstance(parsed, dict) else parsed
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError("expected a JSON array of non-empty strings")
    seen: dict[str, None] = {}
    for x in raw:
        seen.setdefault(x.strip(), None)
    return list(seen)


def _scope_namespaces(scope_type: str, scope_value: str) -> list[str]:
    """The namespaces a namespace scope names; none for any other scope, or a list it
    cannot read (which the saga refuses as unreadable)."""
    if scope_type == "namespace":
        return [scope_value]
    if scope_type == "namespace_list":
        try:
            return parse_namespace_list(scope_value)
        except ValueError:
            return []
    return []


def names_reserved(scope_type: str, scope_value: str) -> bool:
    """Whether a namespace scope names a mirror or a code store."""
    return any(is_reserved_name(ns) for ns in _scope_namespaces(scope_type, scope_value))


def only_reserved(scope_type: str, scope_value: str) -> bool:
    """Whether a namespace scope names mirrors and code stores and nothing else: such a saga
    is a platform admin's to see."""
    names = _scope_namespaces(scope_type, scope_value)
    return bool(names) and all(is_reserved_name(ns) for ns in names)


def shown_scope(scope_type: str, scope_value: str) -> str:
    """A saga's scope as it is answered or audited: a mirror's or a code store's name as
    `-`, a namespace list without them, every other scope as it is."""
    if scope_type == "namespace":
        return "-" if is_reserved_name(scope_value) else scope_value
    names = _scope_namespaces(scope_type, scope_value)
    kept = [ns for ns in names if not is_reserved_name(ns)]
    if kept == names:
        return scope_value
    parsed = json.loads(scope_value)
    return json.dumps({**parsed, "namespaces": kept} if isinstance(parsed, dict) else kept)


def names_namespace(scope_type: str, scope_value: str, namespace: str) -> bool | None:
    """Whether a namespace scope names `namespace`: None for a scope that is not a
    namespace's, or a list it cannot read."""
    if scope_type == "namespace":
        return scope_value == namespace
    if scope_type == "namespace_list":
        try:
            return namespace in parse_namespace_list(scope_value)
        except ValueError:
            return None
    return None


def may_cover(scope_type: str, scope_value: str, namespace: str) -> bool:
    """Whether an erasure of this scope may reach rows of `namespace`. A user scope always
    may (a caller narrows those by writer); an unreadable list or unknown scope does too."""
    return names_namespace(scope_type, scope_value, namespace) is not False


def may_have_tombstoned(scope_type: str, purge: bool, census: str, *, completed: bool) -> bool:
    """Whether an older build may have tombstoned, rather than deleted, the rows of the saga
    a ledger row records. Every saga this build runs deletes and records `purge` true. An
    older build recorded false where it tombstoned, except before the ledger kept a census:
    a single namespace's saga then recorded the `purge` asked for, tombstoned anyway and
    completed with no census."""
    if not purge:
        return True
    return completed and scope_type == "namespace" and not census


def _scope_object(scope_value: str) -> dict[str, Any] | None:
    """A `namespace_list` scope_value written as an object; None for a bare array or
    text that is not JSON."""
    try:
        parsed = json.loads(scope_value or "")
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_external_flag(scope_value: str, default: bool = True) -> bool:
    """The `external` flag a `namespace_list` object stores, so a resumed saga (the
    recovery worker re-reads the ledger row) keeps the requester's choice; `default`
    for a bare array or a missing key."""
    return bool((_scope_object(scope_value) or {}).get("external", default))


def names_purge(scope_value: str) -> bool:
    """Whether a `namespace_list` object still carries the removed `purge` key, which the
    request names in `ignored_args`: every erasure deletes."""
    return "purge" in (_scope_object(scope_value) or {})
