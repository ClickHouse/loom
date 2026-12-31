"""The code namespaces an audit answer's rows name that its reader may be shown: those
`code.repos` lists to the caller (`server/code/domain/audit_names.py` scopes each row
by them)."""

from __future__ import annotations

from collections.abc import Iterable

from server.auth.context import current_auth
from server.code.domain.audit_names import audit_namespaces


async def listed_namespaces(org: str, rows: Iterable[tuple[str, str]]) -> frozenset[str]:
    """The code namespaces, among those the rows of `rows` name (`audit_namespaces`: a
    group edit's members, a trunk access change's branches), that `code.repos` lists to
    the caller, readable or request-only: the ones `caller_audit_subject` names to it.
    `rows` are `(event_type, subject)` pairs of one audit answer in `org`, read with one
    listing read. Rows of other events cost no read."""
    from server.code.app.repos import listed

    named = {ns for event, subject in rows for ns in audit_namespaces(event, subject)}
    return await listed(current_auth(), org, named)
