"""A namespace's person-grouping policy: when `namespace.register` and
`collection.settings_set` may change it, the audit row of a change, and which namespaces
of a read deny it (`server.identity.domain.facet_grouping`). The policy is read per
request and never cached: an `allow` kept after an administrator set `deny` would serve
the grouping."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.auth import machines
from server.core.ch import CHClient
from server.core.error_summary import error_summary
from server.core.errors import OverloadedError
from server.core.logging_config import log_value
from server.identity.domain.facet_grouping import (
    ALLOW,
    FACET_GROUPING_MIGRATION,
    GroupingPolicy,
    denies,
    served,
)
from server.identity.store import namespaces as namespaces_repo
from server.observability import audit
from server.observability.budget_shape import note_budget_shape

log = logging.getLogger(__name__)

POLICY_UNREAD: Final = "the person grouping setting could not be read; nothing was counted"


def policy_of(row: Mapping[str, Any] | None) -> GroupingPolicy:
    """The policy a registry row holds as the reads serve it (`served`): `deny` for a
    stored value this build does not know, `allow` for no row."""
    return served((row or {}).get("facet_person_grouping", ALLOW))


async def admit(sent: str | None, existing: Mapping[str, Any] | None, ch: CHClient) -> bool:
    """Whether `sent` changes the policy `existing` holds. A change is refused, 503
    `rollout_incomplete`, until every live replica runs FACET_GROUPING_MIGRATION: a
    replica below it rewrites the registry row without the column, which reads `allow`
    again. Nothing is read for a call that sends none or the stored value. A change notes
    the `person_grouping` shape, which `namespace.register` prices; `collection.settings_set`
    declares no such shape and keeps its base budget."""
    if sent is None or sent == policy_of(existing):
        return False
    await machines.require_fleet(ch, FACET_GROUPING_MIGRATION)
    note_budget_shape("person_grouping")
    return True


async def record_change(
    org: str, namespace: str, was: GroupingPolicy, now: GroupingPolicy, *, actor: str
) -> None:
    """The audit row of a change `admit` let through, with the policy before and after."""
    await audit.emit(
        "namespace.facet_person_grouping",
        org=org,
        namespace=namespace,
        actor=actor,
        subject={"from": was, "to": now},
    )


async def denied_in(org: str, namespaces: Sequence[str]) -> tuple[str, ...]:
    """The namespaces among `namespaces` that deny grouping by a person facet, sorted. A
    namespace with no registry row denies nothing. A failed read refuses, 503 with
    `retry_after_s` 1: a grouping is never served unchecked."""
    try:
        rows = await namespaces_repo.person_grouping(org, namespaces)
    except Exception as e:  # an unread policy refuses the read, never serves it
        log.warning("person grouping of org %s unread: %s", log_value(org), error_summary(e))
        raise OverloadedError(POLICY_UNREAD, retry_after_s=1) from e
    return tuple(sorted(ns for ns, value in rows.items() if denies(value)))
