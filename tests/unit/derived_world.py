"""The derived rows of a person erasure in memory, over `speaker_world`: documents built
from the person's items with their stored revisions, memory and shadow rows with their
versions (each value stored as `memory.set` stores it, its JSON), the preview record's
derived rows and runs, and every erase, scrub and wait a step makes.
`DerivedWorld.install` puts it in place of the stores `speaker_derived` reads and writes.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core.naming import is_shadow
from server.erasure.app import hold_waits
from server.erasure.domain import speaker_match as sm
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.knowledge.app import speaker_documents
from server.knowledge.store.document_purge import PurgeResult, RevisionPlan
from server.knowledge.store.documents import DocumentRow
from server.memory.app import derived_erasure
from server.memory.domain.lineage import MemoryKey
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import ERASURE_ID, NS, ORG, World

WIKI = "wiki"


@dataclass
class Page:
    """A derived document: its head and its stored revisions below it."""

    namespace: str
    uri: str
    revisions: dict[int, str]  # revision -> text, the head the highest
    held: tuple[int, ...] = ()
    deleted: bool = False  # its writer deleted it: the head is a restorable tombstone

    @property
    def head(self) -> int:
        return max(self.revisions)


@dataclass
class Memo:
    """A derived memory row: its versions, oldest first, the newest its head. A value is
    any JSON value `memory.set` takes."""

    key: MemoryKey
    values: list[Any]
    redacted: set[int] = field(default_factory=set)
    tombstoned: bool = False

    def version(self, i: int) -> int:
        return (i + 1) * 100


@dataclass
class DerivedWorld:
    world: World
    pages: dict[tuple[str, str], Page] = field(default_factory=dict)
    memos: dict[MemoryKey, Memo] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    waits: list[dict[str, Any]] = field(default_factory=list)
    wait_rows: list[dict[str, Any]] = field(default_factory=list)

    def page(
        self,
        uri: str,
        *texts: str,
        ns: str = WIKI,
        held: tuple[int, ...] = (),
        deleted: bool = False,
    ) -> Page:
        p = Page(ns, uri, {i + 1: t for i, t in enumerate(texts)}, held, deleted)
        self.pages[(ns, uri)] = p
        return p

    def memo(self, key: str, *values: Any, ns: str = WIKI, agent: str = "bot") -> Memo:
        m = Memo((ns, agent, "-", "-", key), list(values))
        self.memos[m.key] = m
        return m

    def preview_row(
        self,
        key: str,
        kind: str,
        stored_ns: str,
        sources: Sequence[str | tuple[str, str]],
        *,
        ns: str = NS,
        state: str = "listed",
    ) -> None:
        """A preview_derived row of block `ns`, built from `sources` (addresses there, or
        (namespace, address) pairs), as the saga copied it under its erasure id."""
        value = {
            "kind": kind,
            "basis": "quotes",
            "state": state,
            "reach": state != "outside",
            "namespace": stored_ns,
            "sources": sorted([ns, s] if isinstance(s, str) else list(s) for s in sources),
            "path": "derived_from",
        }
        self.world.item_store[(ERASURE_ID, speaker_items.PREVIEW_DERIVED, ns, key)] = (
            speaker_items.dumps(value)
        )

    def preview_runs(self, uri: str, words: Sequence[str], *, ns: str = NS) -> None:
        """The keyed runs a preview recorded for one of the person's items."""
        runs = sorted(sm.text_run_hashes(ORG, list(words)))
        self.world.item_store[(ERASURE_ID, speaker_items.PREVIEW_RUNS, ns, uri)] = (
            speaker_items.dumps({"runs": runs})
        )

    def copy_preview(self) -> None:
        """The preview record's documents under the erasure's id, as speaker.suppress copies."""
        for (the_id, kind, n, k), v in list(self.world.item_store.items()):
            if the_id == sw.PREVIEW_ID and kind == speaker_items.PREVIEW_DOC:
                self.world.item_store[(ERASURE_ID, kind, n, k)] = v

    def items(self) -> dict[str, dict[str, Any]]:
        return self.world.recorded("derived")

    def install(self, monkeypatch: pytest.MonkeyPatch) -> DerivedWorld:
        d = self
        d.calls = d.world.calls  # one log of the saga's records and the derived writes

        def doc_row(p: Page) -> DocumentRow:
            return DocumentRow(
                org=ORG,
                namespace=p.namespace,
                source_uri=p.uri,
                doc_id=f"doc-{p.uri}",
                title="Notes",
                content=p.revisions[p.head],
                version=p.head * 10,
                revision=p.head,
                ingested_at=sw.WHEN,
                superseded_at=sw.WHEN if p.deleted else None,
            )

        async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, DocumentRow]:
            return {u: doc_row(d.pages[(ns, u)]) for u in uris if (ns, u) in d.pages}

        async def document_revisions(
            org: str, ns: str, uri: str, head_revision: int, *, limit: int = 2, **kw: Any
        ) -> AsyncIterator[list[derived_rows.Version]]:
            p = d.pages[(ns, uri)]
            below = [
                derived_rows.Version(r, "", ("Notes", t))
                for r, t in sorted(p.revisions.items())
                if r < head_revision
            ]
            for i in range(0, len(below), limit):  # pages of two: a read past the first
                yield below[i : i + limit]

        async def revision_plan(
            org: str, ns: str, revisions: Mapping[str, Sequence[int]]
        ) -> RevisionPlan:
            pairs = sorted(
                (u, r)
                for u, rs in revisions.items()
                for r in rs
                if (ns, u) in d.pages and r < d.pages[(ns, u)].head
            )
            return RevisionPlan(pairs=pairs, vpairs=[(u, r * 10) for u, r in pairs])

        async def purge_revisions(
            org: str, ns: str, revisions: Mapping[str, Sequence[int]], **kw: Any
        ) -> RevisionPlan:
            d.calls.append(
                "purge_revisions:"
                + ",".join(f"{u}@{list(r)}" for u, r in sorted(revisions.items()))
            )
            for u, rs in revisions.items():
                for r in rs:
                    if r < d.pages[(ns, u)].head:
                        d.pages[(ns, u)].revisions.pop(r, None)
            return RevisionPlan()

        async def revision_residue(org: str, ns: str, plan: RevisionPlan) -> dict[str, int]:
            n = sum(
                1
                for u, r in plan.pairs
                if r in d.pages.get((ns, u), Page(ns, u, {0: ""})).revisions
            )
            return {"loom.documents": n} if n else {}

        async def erase_derived(org: str, ns: str, uris: Sequence[str], **kw: Any) -> PurgeResult:
            d.calls.append("erase_document:" + ",".join(uris))
            for u in uris:
                d.pages.pop((ns, u), None)
            return PurgeResult(done=list(uris), left=[], statements=1)

        async def derived_residue(
            org: str, ns: str, uris: Sequence[str], *, erasure_id: str
        ) -> dict[str, int]:
            n = sum(1 for u in uris if (ns, u) in d.pages)
            return {"loom.documents": n} if n else {}

        async def memory_heads_at(
            org: str, keys: Sequence[MemoryKey], **kw: Any
        ) -> dict[MemoryKey, derived_rows.MemoryHead]:
            out = {}
            for k in keys:
                m = d.memos.get(k)
                if m is None:
                    continue
                top = len(m.values) - 1
                out[k] = derived_rows.MemoryHead(
                    *k[:4],
                    memory_key=k[4],
                    memory_id=f"id-{k[4]}",
                    version=m.version(top),
                    value=json.dumps(m.values[top]),
                    label_set_id=0,
                    gone=m.tombstoned or top in m.redacted,
                    tombstoned=m.tombstoned,
                )
            return out

        async def memory_versions(
            org: str, key: MemoryKey, *, limit: int = 2, **kw: Any
        ) -> AsyncIterator[list[derived_rows.MemoryVersion]]:
            m = d.memos.get(key)
            if m is None:
                return
            out = [
                derived_rows.MemoryVersion(
                    f"id-{key[4]}", m.version(i), json.dumps(v), i in m.redacted, False
                )
                for i, v in enumerate(m.values)
            ]
            if m.tombstoned:
                out[-1] = derived_rows.MemoryVersion(
                    out[-1].memory_id, out[-1].version, out[-1].value, out[-1].redacted, True
                )
            for i in range(0, len(out), limit):  # pages of two: a read past the first
                yield out[i : i + limit]

        def unredacted(m: Memo) -> set[int]:
            return {m.version(i) for i in range(len(m.values)) if i not in m.redacted}

        async def memory_left(org: str, keys: Sequence[MemoryKey], **kw: Any) -> int:
            d.calls.append(f"memory_left:{len(keys)}")
            return sum(len(unredacted(d.memos[k])) for k in set(keys) if k in d.memos)

        async def versions_left(
            org: str, versions: Sequence[tuple[MemoryKey, str, int]], **kw: Any
        ) -> int:
            return sum(1 for k, _m, v in versions if k in d.memos and v in unredacted(d.memos[k]))

        async def tombstone(org: str, key: MemoryKey, *, trace: str) -> bool:
            d.calls.append(f"tombstone:{key[4]}")
            m = d.memos[key]
            if m.tombstoned:
                return False
            m.values.append(m.values[-1])
            m.tombstoned = True
            return True

        async def redact(
            org: str, versions: Sequence[tuple[str, int]], *, reason: str, redacted_by: str
        ) -> int:
            done = 0
            for memory_id, version in versions:
                for m in d.memos.values():
                    if f"id-{m.key[4]}" != memory_id:
                        continue
                    i = version // 100 - 1
                    if i not in m.redacted:
                        d.calls.append(f"redact:{m.key[4]}@{version}")
                        m.redacted.add(i)
                        done += 1
            return done

        async def held_documents(
            org: str, ns: str, uris: Sequence[str], *, held: Any = None
        ) -> dict[str, tuple[int, ...]]:
            out = {u: d.world.holds[(ns, u)] for u in uris if (ns, u) in d.world.holds}
            out |= {
                u: d.pages[(ns, u)].held
                for u in uris
                if (ns, u) in d.pages and d.pages[(ns, u)].held
            }
            return out

        async def held_set(org: str, ns: str) -> Any:
            from server.knowledge.domain.legal_holds import HeldSet

            docs = {u: ids for (n, u), ids in d.world.holds.items() if n == ns}
            docs |= {p.uri: p.held for p in d.pages.values() if p.namespace == ns and p.held}
            return HeldSet({}, docs)

        async def record_waits(
            org: str, ns: str, erasure_id: str, scope_type: str, held: Any, **kw: Any
        ) -> int:
            d.calls.append(f"wait:{scope_type}:" + ",".join(sorted(held)))
            d.waits.append({"namespace": ns, "scope_type": scope_type, "docs": dict(held), **kw})
            return len(held)

        async def derived_waits(
            org: str, erasure_ids: Sequence[str], **kw: Any
        ) -> list[dict[str, Any]]:
            return [r for r in d.wait_rows if r["erasure_id"] in erasure_ids]

        async def admin_namespaces(org: str, namespaces: Sequence[str]) -> set[str]:
            return {ns for ns in namespaces if ns != "restricted"}

        from server.knowledge.app import legal_holds

        monkeypatch.setattr(speaker_documents, "derived_heads", derived_heads)
        monkeypatch.setattr(speaker_documents, "revision_plan", revision_plan)
        monkeypatch.setattr(speaker_documents, "purge_revisions", purge_revisions)
        monkeypatch.setattr(speaker_documents, "revision_residue", revision_residue)
        monkeypatch.setattr(speaker_documents, "erase_derived", erase_derived)
        monkeypatch.setattr(speaker_documents, "derived_residue", derived_residue)
        monkeypatch.setattr(derived_rows, "document_revisions", document_revisions)
        monkeypatch.setattr(derived_rows, "memory_heads_at", memory_heads_at)
        monkeypatch.setattr(derived_rows, "memory_versions", memory_versions)
        monkeypatch.setattr(derived_rows, "memory_left", memory_left)
        monkeypatch.setattr(derived_rows, "versions_left", versions_left)
        monkeypatch.setattr(derived_erasure, "tombstone", tombstone)
        monkeypatch.setattr(derived_erasure, "redact", redact)
        monkeypatch.setattr(legal_holds, "held_documents", held_documents)
        monkeypatch.setattr(legal_holds, "held_set", held_set)
        monkeypatch.setattr(hold_waits, "record_waits", record_waits)
        monkeypatch.setattr(hold_waits, "admin_namespaces", admin_namespaces)
        monkeypatch.setattr(waits_store, "derived_waits", derived_waits)
        return d


def install(monkeypatch: pytest.MonkeyPatch) -> DerivedWorld:
    return DerivedWorld(World().install(monkeypatch)).install(monkeypatch)


def doc_key(uri: str, ns: str = WIKI) -> str:
    return derived_rows.document_key(ns, uri)


def memo_key(m: Memo) -> str:
    return derived_rows.memory_key_text("shadow" if is_shadow(m.key[0]) else "memory", m.key)


def value(raw: str) -> dict[str, Any]:
    return json.loads(raw or "{}")
