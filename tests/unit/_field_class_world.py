"""An org whose namespaces declare field classes, for a test of what a read masks: the
declarations, the classes the caller reads in each namespace, the values each item holds,
the owners of mirrors and the masking metric answer from here, and every other read is
the test's own. `parties_world` leaves the classes a request reads to the real
`field_access.held`, for a test of a request with another party."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest

from server.auth import authz, fail_closed, field_access, reach, sharing
from server.auth.jwt import AuthInfo
from server.core import grant_cache
from server.core.field_classes import Declaration, Held, OrgClasses
from server.knowledge.app import field_masking
from server.knowledge.store import field_classes as store
from server.knowledge.store import mirrors
from server.observability import metrics
from server.operations.base import Role
from tests.unit.audience_forms import gate_reach
from tests.unit.principals import principal


class ClassedWorld:
    """`declared` the org's declarations; `held` the classes the caller reads per
    namespace (none where unset); `unverified` the namespaces whose classes are read while
    a role they rest on cannot be, which the read notes as the tree's reads do; `values`
    what each item holds; `reads` each values read and `counted` each count of
    `loom.read.masked_values`, in order."""

    def __init__(self, declared: Iterable[Declaration]) -> None:
        self.declared = list(declared)
        self.held: dict[str, Held] = {}
        self.unverified: set[str] = set()
        self.values: list[store.ItemValue] = []
        self.owners: dict[tuple[str, str], str] = {}
        self.counted: list[tuple[str, str, int]] = []
        self.reads: list[tuple[Any, Any, int]] = []

    def value(
        self,
        uri: str,
        value: str,
        ns: str = "support",
        field: str = "customer",
        value_type: str = "keyword",
    ) -> None:
        self.values.append(store.ItemValue(ns, uri, field, value, value_type))


def classed_world(monkeypatch: pytest.MonkeyPatch, declared: Iterable[Declaration]) -> ClassedWorld:
    w = ClassedWorld(declared)

    async def org_classes(org: str) -> OrgClasses:
        return OrgClasses.build(w.declared)

    async def held(org: str, namespace: str) -> Held:
        if namespace in w.unverified:
            fail_closed.note_unreadable()
        return w.held.get(namespace, Held(False))

    async def item_values(
        org: str, items: Any, pairs: Any, *, limit: int, **_: Any
    ) -> list[store.ItemValue]:
        w.reads.append((list(items), list(pairs), limit))
        wanted = set(items)
        return [v for v in w.values if (v.namespace, v.source_uri) in wanted][:limit]

    async def owners_of(keys: Any, **_: Any) -> dict[tuple[str, str], str]:
        return {k: w.owners[k] for k in keys if k in w.owners}

    def record(*, cls: str, surface: str, n: int) -> None:
        w.counted.append((cls, surface, n))

    monkeypatch.setattr(field_masking, "org_classes", org_classes)
    monkeypatch.setattr(field_access, "held", held)
    monkeypatch.setattr(store, "item_values", item_values)
    monkeypatch.setattr(mirrors, "owners_of", owners_of)
    monkeypatch.setattr(metrics, "record_masked_values", record)
    return w


def parties_world(monkeypatch: pytest.MonkeyPatch, declared: Iterable[Declaration]) -> None:
    """An org that declares `declared`, its classes read by the real `field_access.held`:
    the gate admits the caller as admin of every namespace, and the grants of every other
    party of a request list no class."""
    declarations = list(declared)

    async def org_classes(org: str) -> OrgClasses:
        return OrgClasses.build(declarations)

    async def admitted(org: str, namespace: str, role: Role) -> bool:
        return True

    async def no_grant_role(org: str, namespace: str, subject: str) -> Role | None:
        return None

    async def no_grants(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={})

    async def no_classes(org: str, subjects: Any, namespace: str) -> frozenset[str]:
        return frozenset()

    async def no_creator(org: str, subject: str) -> str | None:
        return None

    monkeypatch.setattr(field_masking, "org_classes", org_classes)
    monkeypatch.setattr(authz, "row_reach", admitted)
    monkeypatch.setattr(authz, "subject_grant_role", no_grant_role)
    monkeypatch.setattr(grant_cache, "grant_map", no_grants)
    monkeypatch.setattr(sharing, "granted_classes", no_classes)
    monkeypatch.setattr(field_access, "inheriting_creator", no_creator)


async def requests_with_another_party(
    monkeypatch: pytest.MonkeyPatch, op: str, *, org: str, namespace: str
) -> list[tuple[AuthInfo, reach.Reach]]:
    """Five requests `parties_world` admits as an admin of `namespace`, each with another
    party: the person `ci` under the audience `group:g` as the gate binds it for `op`, the
    agent `sa:helper:triage` of a bot, the person `u1` whose call runs through the bot
    `sa:helper`, and the person `u1` and the bot `sa:helper` on a call the trusted caller
    `gateway` carries. A case runs each inside `acting_as(auth)` and `reach.bound(bound)`,
    past the gate, which answers a narrowed audience 403 `audience_unsupported` before the
    handler for an op that cannot keep its answer to one: the first reaches such an op's
    handler here alone."""

    def admin(subject: str, **fields: Any) -> AuthInfo:
        return principal(
            "admin",
            org=org,
            namespaces=(namespace,),
            subject=subject,
            service_account=subject.startswith("sa:"),
            **fields,
        )

    by_token = [
        admin("sa:helper:triage"),
        admin("u1", impersonated_by="sa:helper"),
        admin("u1", impersonated_by="gateway"),
        admin("sa:helper", impersonated_by="gateway"),
    ]
    return [
        await gate_reach(monkeypatch, op, "field", "admin", org=org),
        *((auth, reach.for_token(auth, org)) for auth in by_token),
    ]
