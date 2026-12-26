"""A fake store for a source's link profile: the rules table's rows by version, the audit
rows, the extractor versions holding audit samples and those an apply retired, and an
open gate, a namespace admin, a free sources lease and the source still registered unless
a test says otherwise."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import AuthInsufficientError
from server.knowledge.app import item_links_write, source_profile, sources
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import item_derive, link_audits, source_rules
from tests.fixtures.links.relation_seed_world import world as relation_world

ORG, NS = "acme", "eng"
SOURCE = KnowledgeSource(ORG, NS, "tickets", "linear", "11111111-2222-4333-8444-000000000001")
AT = datetime(2026, 12, 1, 9, 0)


class ProfileWorld:
    """Every rule row written, the audit rows, and the switches a test turns."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.audits: list[dict[str, Any]] = []
        self.inserts: list[list[dict[str, Any]]] = []
        self.order: list[str] = []
        self.admin = True
        self.gate = True
        self.removed = False
        # the source the registry holds under the name
        self.source = SOURCE
        # the source's live copies, as a backfill would count them
        self.copies = 0
        # its re-derivation rows, by (namespace, state key)
        self.derive_rows: dict[tuple[str, str], dict[str, Any]] = {}
        # the (extractor, version) pairs its extractor audits hold samples of, and those an
        # apply retired, in order
        self.audited: set[tuple[str, int]] = set()
        self.retired: list[tuple[str, int]] = []

    def store(self, p: SourceProfile, version: int, extra: dict[str, Any] | None = None) -> None:
        """`p` stored at `version` by an earlier apply."""
        at = self.next_version()
        self.rows += [
            source_rules.profile_row(
                SOURCE, kind, rule_id, value, created_by="ops@acme.com", created_at=AT, version=at
            )
            for kind, rule_id, value in profiles.encode(p, version, extra=extra or {})
        ]

    def next_version(self) -> int:
        return max((int(r["version"]) for r in self.rows), default=0) + 1

    def live(self) -> list[dict[str, Any]]:
        """The newest row of each rule id that reads active, as FINAL reads them."""
        newest: dict[tuple[str, str], dict[str, Any]] = {}
        for r in self.rows:
            k = (r["source_name"], r["rule_id"])
            if k not in newest or r["version"] >= newest[k]["version"]:
                newest[k] = r
        return [r for r in newest.values() if r["state"] == "active"]

    def values(self) -> dict[str, dict[str, Any]]:
        return {r["rule_id"]: json.loads(r["value"]) for r in self.live()}

    async def profile_rows(
        self, org: str, namespace: str, names: Sequence[str], kinds: Sequence[str], **_: Any
    ) -> list[dict[str, Any]]:
        return [r for r in self.live() if r["source_name"] in names and r["kind"] in kinds]

    async def insert(self, rows: Sequence[dict[str, Any]], **_: Any) -> None:
        self.order.append("rows")
        self.inserts.append(list(rows))
        self.rows += [dict(r) for r in rows]

    async def rules_next_version(self, *_: Any, **__: Any) -> int:
        return self.next_version()

    async def emit_strict(self, event_type: str, **kw: Any) -> str:
        self.order.append("audit")
        self.audits.append({"event_type": event_type, **kw})
        return "h"

    async def require_admin(self, org: str, namespace: str, refused: str = "") -> None:
        if not self.admin:
            raise AuthInsufficientError(refused or "a namespace administrator is required")

    async def audited_versions(
        self, org: str, namespace: str, source: str, extractors: Sequence[str], **_: Any
    ) -> set[tuple[str, int]]:
        return {a for a in self.audited if a[0] in extractors}

    async def retire_versions(
        self, org: str, namespace: str, source: str, versions: Sequence[tuple[str, int]], **_: Any
    ) -> None:
        """The store's statement, which it sends only for some version."""
        if versions:
            self.order.append("retire")
            self.retired += versions
            self.audited.difference_update(versions)

    async def links_open(self) -> bool:
        return self.gate

    async def live_count(self, *_: Any, **__: Any) -> int:
        return self.copies

    async def read_keyed(
        self, org: str, keys: Sequence[tuple[str, str]], **_: Any
    ) -> dict[tuple[str, str], dict[str, Any]]:
        return {k: dict(v) for k, v in self.derive_rows.items() if k in keys}

    async def write_state(self, org: str, ns: str, key: str, detail: dict[str, Any]) -> None:
        self.derive_rows[(ns, key)] = dict(detail)

    @contextlib.asynccontextmanager
    async def lease(self, org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        self.order.append("lease")
        yield

    async def get_source(self, org: str, namespace: str, name: str, **_: Any) -> Any:
        """The registry as a read under the lease finds it."""
        return None if self.removed or name != self.source.name else self.source


@pytest.fixture
def profile_world(monkeypatch: pytest.MonkeyPatch) -> ProfileWorld:
    w = ProfileWorld()

    async def registry(org: str, namespace: str) -> Any:
        return relation_world()

    monkeypatch.setattr(source_rules, "profile_rows", w.profile_rows)
    monkeypatch.setattr(source_rules, "insert", w.insert)
    monkeypatch.setattr(source_rules, "rules_next_version", w.rules_next_version)
    monkeypatch.setattr(source_profile.audit, "emit_strict", w.emit_strict)
    monkeypatch.setattr(source_profile, "load_relations", registry)
    monkeypatch.setattr(source_profile, "writer_actor", lambda: "ops@acme.com")
    monkeypatch.setattr(sources, "require_source_admin", w.require_admin)
    monkeypatch.setattr(sources, "sources_lease", w.lease)
    monkeypatch.setattr(sources.store, "get_source", w.get_source)
    monkeypatch.setattr(item_links_write, "links_open", w.links_open)
    monkeypatch.setattr(link_audits, "audited_versions", w.audited_versions)
    monkeypatch.setattr(link_audits, "retire_versions", w.retire_versions)
    monkeypatch.setattr(item_derive, "live_count", w.live_count)
    monkeypatch.setattr(item_derive, "read_keyed", w.read_keyed)
    monkeypatch.setattr(sources.store, "write_backfill_state", w.write_state)
    return w
