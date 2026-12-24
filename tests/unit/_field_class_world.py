"""An org whose namespaces declare field classes, for a test of what a read masks: the
declarations, the classes the caller reads in each namespace, the values each item holds,
the owners of mirrors and the masking metric answer from here, and every other read is
the test's own."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest

from server.auth import field_access
from server.core.field_classes import Declaration, Held, OrgClasses
from server.knowledge.app import field_masking
from server.knowledge.store import field_classes as store
from server.knowledge.store import mirrors
from server.observability import metrics


class ClassedWorld:
    """`declared` the org's declarations; `held` the classes the caller reads per
    namespace (none where unset); `values` what each item holds; `reads` each values read
    and `counted` each count of `loom.read.masked_values`, in order."""

    def __init__(self, declared: Iterable[Declaration]) -> None:
        self.declared = list(declared)
        self.held: dict[str, Held] = {}
        self.values: list[store.ItemValue] = []
        self.owners: dict[tuple[str, str], str] = {}
        self.counted: list[tuple[str, str, int]] = []
        self.reads: list[tuple[Any, Any, int]] = []

    def value(self, uri: str, value: str, ns: str = "support", field: str = "customer") -> None:
        self.values.append(store.ItemValue(ns, uri, field, value, "keyword"))


def classed_world(monkeypatch: pytest.MonkeyPatch, declared: Iterable[Declaration]) -> ClassedWorld:
    w = ClassedWorld(declared)

    async def org_classes(org: str) -> OrgClasses:
        return OrgClasses.build(w.declared)

    async def held(org: str, namespace: str) -> Held:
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
