"""A namespace's or collection's attribution opt-out change on `namespace.register` and
`collection.settings_set`: its dry run, which counts the stored meeting maps it rewrites,
and its part of the call's `preview_sha256` (`settings_preview.judge`,
`server.knowledge.app.attribution_optout`)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from server.auth import machines, reach
from server.core.errors import BackendUnavailableError
from server.identity.api.models_attribution import AttributionPreview, OptOutEntryOut
from server.knowledge.domain.attribution_optout import COLUMN, decode, encode
from server.knowledge.domain.source_controls import OPTOUT_UNREADABLE
from server.observability import audit

if TYPE_CHECKING:
    # Imported where it is called: it reaches the memory read paths, which reach the
    # namespace registry that imports this module.
    from server.knowledge.app import attribution_optout

CHANGED_EVENT = "namespace.attribution_opt_out.changed"
OPT_OUT_FIELDS = ("attribution_opt_out_add", "attribution_opt_out_remove")
# The lists of the same inputs that name namespaces: a default label, the replacements of
# an archived namespace and a default answer set.
NAMESPACE_LISTS = ("default_label", "preferred_namespaces", "assistant_default_namespaces")
_UNREAD = (
    "Loom couldn't read this namespace's opt-out list, so nothing was changed. Try again "
    "in a minute."
)


class _Fields(Protocol):
    org: str
    namespace: str
    attribution_opt_out_add: list[str] | None
    attribution_opt_out_remove: list[str] | None


@dataclass(frozen=True, slots=True)
class Change:
    planned: attribution_optout.Planned

    @property
    def hash(self) -> str:
        """The change's part of the call's `preview_sha256`."""
        return self.planned.attribution_hash

    def preview(self, preview_sha256: str) -> AttributionPreview:
        """The counts with the call's value ('' on the answer that wrote the change)."""
        p = self.planned
        return AttributionPreview(
            meeting_maps=len(p.maps),
            held=p.held,
            mirrored=p.mirrored,
            added=p.joining,
            removed=p.leaving,
            preview_sha256=preview_sha256,
        )

    def column(self) -> dict[str, str]:
        """The registry row's column as the confirmed change stores it."""
        return {COLUMN: encode(self.planned.entries)}


def changes(input: _Fields) -> bool:
    return bool(input.attribution_opt_out_add or input.attribution_opt_out_remove)


def person_fields(input: Any) -> tuple[str, ...]:
    """The opt-out lists the call sent: a person's decision about people, which MCP
    refuses (`Operation.person_fields`)."""
    return tuple(f for f in OPT_OUT_FIELDS if getattr(input, f, None))


def audit_subject(input: Any, _response: Any) -> dict[str, Any]:
    """The op's audit row: the input as rows are shaped (`audit.input_subject`), each
    opt-out list as how many people it names, never an address or its hash, and each list
    of namespaces (`NAMESPACE_LISTS`) the call sends as how many it names, never a name or
    the length of one: every viewer of the namespace reads the row."""
    subject = audit.input_subject(input)
    for f in OPT_OUT_FIELDS:
        if f in subject:
            subject[f] = len(getattr(input, f, None) or [])
    for f in NAMESPACE_LISTS:
        sent = getattr(input, f, None)
        if f in subject and sent is not None:
            subject[f] = len(sent)
    return subject


async def plan(
    input: _Fields, existing: Mapping[str, Any] | None, ch: Any, *, actor: str
) -> Change | None:
    """The call's change to the list, None when it sends none. Planned whatever else the
    call does, and judged with the call's other previewed part (`settings_preview.judge`).
    503 `OVERLOADED` until every replica stores the list, 503 `optout_unreadable` when the
    stored list does not read."""
    if not changes(input):
        return None
    from server.knowledge.app import attribution_optout

    await machines.require_fleet(ch, attribution_optout.ATTRIBUTION_OPT_OUT_MIGRATION)
    try:
        current = decode((existing or {}).get(COLUMN))
    except ValueError as e:
        raise BackendUnavailableError(
            _UNREAD, reason=OPTOUT_UNREADABLE, retry_after_s=5, retryable=True
        ) from e
    planned = await attribution_optout.plan_change(
        input.org,
        input.namespace,
        current,
        input.attribution_opt_out_add or [],
        input.attribution_opt_out_remove or [],
        actor=actor,
    )
    return Change(planned)


async def audit_change(org: str, namespace: str, change: Change, *, actor: str) -> None:
    """The confirmed change's audit row, counts only."""
    p = change.planned
    await audit.emit(
        CHANGED_EVENT,
        org=org,
        namespace=namespace,
        actor=actor,
        subject={
            "added": p.joining,
            "removed": p.leaving,
            "meeting_maps": len(p.maps),
            "held": p.held,
        },
    )


def start_rewrite(org: str, namespace: str) -> None:
    """Start the rewrite of the namespace's meeting maps to its stored list, after the
    response. Called once the account lock is released: a task started under it would run
    each statement with the lock's bound and sequential reads (`ch.shared_context`)."""
    from server.knowledge.app import attribution_optout

    attribution_optout.schedule_rewrite(org, namespace)


def read_back(row: Mapping[str, Any] | None) -> list[OptOutEntryOut] | None:
    """The stored list as an administrator reads it; None when it does not read."""
    try:
        entries = decode((row or {}).get(COLUMN))
    except ValueError:
        return None
    return [OptOutEntryOut(hint=e.hint, added_at=e.added_at) for e in entries]


def served(row: Mapping[str, Any] | None, *, admin: bool) -> list[OptOutEntryOut] | None:
    """The list as `namespace.get` serves it (`read_back`): to an admin of the namespace,
    unless an audience narrows the request (`server.auth.reach`), whose people read the
    answer and hold no admin's role; None to anyone else."""
    return read_back(row) if admin and not reach.narrowed() else None


__all__ = [
    "CHANGED_EVENT",
    "NAMESPACE_LISTS",
    "OPT_OUT_FIELDS",
    "Change",
    "audit_change",
    "audit_subject",
    "changes",
    "person_fields",
    "plan",
    "read_back",
    "served",
    "start_rewrite",
]
