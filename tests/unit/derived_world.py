"""The derived rows of a person erasure in memory, over `speaker_world`: documents built
from the person's items with their stored revisions, memory and shadow rows with their
versions (each value stored as `memory.set` stores it, its JSON, a tombstone carrying the
value it deleted), the writes held to their keys, the preview record's derived rows and
runs, and every erase, scrub, wait and cache drop a step makes. `DerivedWorld.install` puts
it in place of the stores `speaker_derived` reads and writes.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.core.naming import is_shadow
from server.erasure.app import hold_waits, speaker_saga
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store import hold_waits as waits_store
from server.knowledge.app import speaker_documents
from server.knowledge.store.document_purge import PurgeResult, RevisionPlan
from server.knowledge.store.documents import DocumentRow
from server.memory.app import derived_erasure
from server.memory.domain.lineage import MemoryKey
from server.memory.store import pg_held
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
    """A derived memory row: its versions, oldest first, the newest its head, and which
    of them are tombstones. A value is any JSON value `memory.set` takes."""

    key: MemoryKey
    values: list[Any]
    redacted: set[int] = field(default_factory=set)
    tombs: set[int] = field(default_factory=set)
    label_set_id: int = 0  # a shadow row's label set

    @property
    def tombstoned(self) -> bool:
        return len(self.values) - 1 in self.tombs

    @tombstoned.setter
    def tombstoned(self, deleted: bool) -> None:
        """The head made a tombstone (its writer deleted it), or a live row again."""
        (self.tombs.add if deleted else self.tombs.discard)(len(self.values) - 1)

    def version(self, i: int) -> int:
        return (i + 1) * 100

    def write(self, value: Any) -> None:
        """A writer's `memory.set`: a new live head."""
        self.values.append(value)


@dataclass
class DerivedWorld:
    world: World
    pages: dict[tuple[str, str], Page] = field(default_factory=dict)
    memos: dict[MemoryKey, Memo] = field(default_factory=dict)
    held: dict[str, tuple[MemoryKey, Any]] = field(default_factory=dict)  # id -> key, value
    calls: list[str] = field(default_factory=list)
    waits: list[dict[str, Any]] = field(default_factory=list)
    wait_rows: list[dict[str, Any]] = field(default_factory=list)
    dropped: list[set[str]] = field(default_factory=list)  # each cache drop's namespaces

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

    def memo(
        self, key: str, *values: Any, ns: str = WIKI, agent: str = "bot", label_set_id: int = 0
    ) -> Memo:
        m = Memo((ns, agent, "-", "-", key), list(values), label_set_id=label_set_id)
        self.memos[m.key] = m
        return m

    def hold(self, held_id: str, key: str, value: Any, *, agent: str = "bot") -> None:
        """A write held to `key` of the wiki under `agent` (the Postgres authority)."""
        self.held[held_id] = ((WIKI, agent, "-", "-", key), value)

    def preview_row(
        self,
        key: str,
        kind: str,
        stored_ns: str,
        sources: Sequence[str | tuple[str, str]],
        *,
        ns: str = NS,
        state: str = "listed",
        line: str | None = None,
    ) -> None:
        """A preview_derived row of block `ns`, built from `sources` (addresses there, or
        (namespace, address) pairs), as the saga copied it under its erasure id; with
        `line`, a per-item row counted on that mirror line ('' for none)."""
        value = {
            "kind": kind,
            "basis": "quotes",
            "state": state,
            "reach": state != "outside",
            "namespace": stored_ns,
            "sources": sorted([ns, s] if isinstance(s, str) else list(s) for s in sources),
            "path": "derived_from",
        }
        if line is not None:
            value |= {"per_item": True, "line": line}
        self.world.item_store[(ERASURE_ID, speaker_items.PREVIEW_DERIVED, ns, key)] = (
            speaker_items.dumps(value)
        )

    def preview_runs(self, uri: str, *, ns: str = NS) -> None:
        """The run row the preview recorded for one of the person's items, under the
        erasure's id, as speaker.suppress copies it."""
        row = (speaker_items.PREVIEW_RUNS, ns, uri)
        self.world.item_store[(ERASURE_ID, *row)] = self.world.item_store[(sw.PREVIEW_ID, *row)]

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

        async def revisions_below(
            org: str, ns: str, below: dict[str, int], *, limit: int = 2, **kw: Any
        ) -> AsyncIterator[list[tuple[str, derived_rows.Version]]]:
            found = [
                (u, derived_rows.Version(r, ("Notes", t)))
                for u in sorted(below)
                for r, t in sorted(d.pages[(ns, u)].revisions.items())
                if r < below[u]
            ]
            while found := [(u, v) for u, v in found if u in below]:
                yield found[:limit]  # pages of two: a read past the first
                found = found[limit:]

        async def revision_numbers_below(
            org: str, ns: str, below: Mapping[str, int], **kw: Any
        ) -> dict[str, list[int]]:
            d.calls.append("revision_numbers_below")
            out = {
                u: sorted(r for r in d.pages[(ns, u)].revisions if r < b)
                for u, b in below.items()
                if (ns, u) in d.pages
            }
            return {u: rs for u, rs in out.items() if rs}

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
            pairs = []
            for u, rs in revisions.items():
                for r in rs:
                    if r < d.pages[(ns, u)].head and r in d.pages[(ns, u)].revisions:
                        del d.pages[(ns, u)].revisions[r]
                        pairs.append((u, r))
            return RevisionPlan(pairs=sorted(pairs))

        async def revision_residue(org: str, ns: str, plan: RevisionPlan) -> dict[str, int]:
            n = sum(
                1
                for u, r in plan.pairs
                if r in d.pages.get((ns, u), Page(ns, u, {0: ""})).revisions
            )
            return {"loom.documents": n} if n else {}

        async def erase_derived(
            org: str, ns: str, revisions: Mapping[str, int], **kw: Any
        ) -> tuple[PurgeResult, list[str]]:
            revised = sorted(
                u for u, r in revisions.items() if (ns, u) in d.pages and d.pages[(ns, u)].head != r
            )
            uris = sorted(set(revisions) - set(revised))
            d.calls.append("erase_document:" + ",".join(uris))
            for u in uris:
                d.pages.pop((ns, u), None)
            return PurgeResult(done=uris, left=[], statements=1), revised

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
                    label_set_id=m.label_set_id,
                    gone=m.tombstoned or top in m.redacted,
                    tombstoned=m.tombstoned,
                )
            return out

        def stored(m: Memo, i: int) -> derived_rows.MemoryVersion:
            return derived_rows.MemoryVersion(
                f"id-{m.key[4]}",
                m.version(i),
                json.dumps(m.values[i]),
                i in m.redacted,
                i in m.tombs,
            )

        async def memory_versions(
            org: str, key: MemoryKey, *, limit: int = 2, **kw: Any
        ) -> AsyncIterator[list[derived_rows.MemoryVersion]]:
            m = d.memos.get(key)
            if m is None:
                return
            out = [stored(m, i) for i in range(len(m.values))]
            for i in range(0, len(out), limit):  # pages of two: a read past the first
                yield out[i : i + limit]

        async def stored_versions(
            org: str, keys: set[MemoryKey], *, limit: int = 2, **kw: Any
        ) -> AsyncIterator[list[tuple[MemoryKey, derived_rows.MemoryVersion]]]:
            found = [
                (k, stored(d.memos[k], i))
                for k in sorted(keys)
                if k in d.memos
                for i in range(len(d.memos[k].values))
                if i not in d.memos[k].redacted
            ]
            while found := [(k, v) for k, v in found if k in keys]:
                d.calls.append(f"stored_versions:{len({k for k, _v in found[:limit]})}")
                yield found[:limit]  # pages of two: a read past the first
                found = found[limit:]

        async def version_above(
            org: str, key: MemoryKey, version: int, **kw: Any
        ) -> derived_rows.MemoryVersion | None:
            m = d.memos.get(key)
            above = [i for i in range(len(m.values)) if m.version(i) > version] if m else []
            return stored(m, above[0]) if m and above else None

        def unredacted(m: Memo) -> set[int]:
            return {m.version(i) for i in range(len(m.values)) if i not in m.redacted}

        async def erased_left(org: str, ends: Sequence[tuple[MemoryKey, int]], **kw: Any) -> int:
            d.calls.append(f"erased_left:{len(ends)}")
            left = 0
            for k, end in set(ends):
                if (m := d.memos.get(k)) is not None:
                    left += sum(1 for v in unredacted(m) if v <= end)
                    left += int(end // 100 - 1 not in m.tombs)
            return left

        async def versions_left(
            org: str, versions: Sequence[tuple[MemoryKey, str, int]], **kw: Any
        ) -> int:
            return sum(1 for k, _m, v in versions if k in d.memos and v in unredacted(d.memos[k]))

        async def tombstone(org: str, key: MemoryKey, *, at: int, trace: str) -> int | None:
            d.calls.append(f"tombstone:{key[4]}")
            m = d.memos.get(key)
            if m is None or m.version(len(m.values) - 1) != at:
                return None
            if m.tombstoned:
                return at
            m.values.append(m.values[-1])  # a tombstone carries the value it deletes
            m.tombstoned = True
            return m.version(len(m.values) - 1)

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

        async def held_writes(
            org: str, namespace: str, keys: Sequence[str]
        ) -> list[pg_held.HeldValue]:
            return [
                pg_held.HeldValue(i, *k[1:], json.dumps(v))
                for i, (k, v) in d.held.items()
                if k[0] == namespace and k[4] in keys
            ]

        async def erase_held(org: str, held_ids: Sequence[str]) -> int:
            gone = [i for i in held_ids if d.held.pop(i, None) is not None]
            d.calls.extend(f"erase_held:{i}" for i in gone)
            return len(gone)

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

        def erasing(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
            return [r for r in rows if r["scope_type"] == waits_store.DERIVED_ERASE]

        async def derived_wait_counts(
            org: str, erasure_ids: Sequence[str], *, kept: str, per_item: str, **kw: Any
        ) -> list[dict[str, Any]]:
            groups: Counter[tuple[str, str, bool, bool, str]] = Counter()
            for r in erasing(d.wait_rows):
                keys = list(r["decision_keys"])
                if r["erasure_id"] in erasure_ids:
                    first = next((k for k in keys if k.startswith(per_item)), "")
                    groups[
                        r["erasure_id"], r["namespace"], r["state"] == "done", kept in keys, first
                    ] += 1
            names = ("erasure_id", "namespace", "done", "kept", "per_item")
            return [{**dict(zip(names, g, strict=True)), "n": n} for g, n in sorted(groups.items())]

        async def derived_waiting(
            org: str,
            erasure_id: str,
            namespaces: Sequence[str],
            *,
            per_item: str,
            limit: int,
            **kw: Any,
        ) -> list[tuple[str, str]]:
            return sorted(
                (r["namespace"], r["source_uri"])
                for r in erasing(d.wait_rows)
                if r["erasure_id"] == erasure_id
                and r["namespace"] in namespaces
                and r["state"] != "done"
                and not any(k.startswith(per_item) for k in r["decision_keys"])
            )[:limit]

        async def preview_holds(
            org: str,
            preview_id: str,
            kind: str,
            namespaces: Sequence[str],
            values_of: Sequence[str],
            **kw: Any,
        ) -> bool:
            d.calls.append("preview_holds")
            flag = kw.get("flag")
            return any(
                (the_id, k) == (preview_id, kind)
                and n in namespaces
                and value(raw).get("kind") in values_of
                and (not flag or value(raw).get(flag) is True)
                for (the_id, k, n, _key), raw in d.world.item_store.items()
            )

        async def preview_holds_copies(
            org: str, preview_id: str, mirrors: Sequence[str], **kw: Any
        ) -> bool:
            if not mirrors:  # no statement, as the store's
                return False
            d.calls.append("preview_holds_copies")
            return any(
                (the_id, k) == (preview_id, speaker_items.PREVIEW_DOC)
                and n in mirrors
                and value(raw).get("state") == speaker_items.MIRROR_STATE
                for (the_id, k, n, _key), raw in d.world.item_store.items()
            )

        async def drop_caches(org: str, namespaces: Any) -> None:
            d.calls.append("drop_caches")
            d.dropped.append(set(namespaces))

        async def admin_namespaces(org: str, namespaces: Sequence[str]) -> set[str]:
            return {ns for ns in namespaces if ns != "restricted"}

        from server.knowledge.app import legal_holds

        monkeypatch.setattr(speaker_documents, "derived_heads", derived_heads)
        monkeypatch.setattr(speaker_documents, "revision_plan", revision_plan)
        monkeypatch.setattr(speaker_documents, "purge_revisions", purge_revisions)
        monkeypatch.setattr(speaker_documents, "revision_residue", revision_residue)
        monkeypatch.setattr(speaker_documents, "erase_derived", erase_derived)
        monkeypatch.setattr(speaker_documents, "derived_residue", derived_residue)
        monkeypatch.setattr(derived_rows, "revisions_below", revisions_below)
        monkeypatch.setattr(derived_rows, "revision_numbers_below", revision_numbers_below)
        monkeypatch.setattr(derived_rows, "memory_heads_at", memory_heads_at)
        monkeypatch.setattr(derived_rows, "memory_versions", memory_versions)
        monkeypatch.setattr(derived_rows, "stored_versions", stored_versions)
        monkeypatch.setattr(derived_rows, "version_above", version_above)
        monkeypatch.setattr(derived_rows, "erased_left", erased_left)
        monkeypatch.setattr(derived_rows, "versions_left", versions_left)
        monkeypatch.setattr(speaker_items, "preview_holds", preview_holds)
        monkeypatch.setattr(speaker_items, "preview_holds_copies", preview_holds_copies)
        monkeypatch.setattr(derived_erasure, "tombstone", tombstone)
        monkeypatch.setattr(derived_erasure, "redact", redact)
        monkeypatch.setattr(derived_erasure, "held_writes", held_writes)
        monkeypatch.setattr(derived_erasure, "erase_held", erase_held)
        monkeypatch.setattr(legal_holds, "held_documents", held_documents)
        monkeypatch.setattr(legal_holds, "held_set", held_set)
        monkeypatch.setattr(hold_waits, "record_waits", record_waits)
        monkeypatch.setattr(hold_waits, "admin_namespaces", admin_namespaces)
        monkeypatch.setattr(waits_store, "derived_wait_counts", derived_wait_counts)
        monkeypatch.setattr(waits_store, "derived_waiting", derived_waiting)
        monkeypatch.setattr(speaker_saga, "drop_answer_caches", drop_caches)
        return d


def install(monkeypatch: pytest.MonkeyPatch) -> DerivedWorld:
    return DerivedWorld(World().install(monkeypatch)).install(monkeypatch)


def doc_key(uri: str, ns: str = WIKI) -> str:
    return derived_rows.document_key(ns, uri)


def memo_key(m: Memo) -> str:
    return derived_rows.memory_key_text("shadow" if is_shadow(m.key[0]) else "memory", m.key)


def value(raw: str) -> dict[str, Any]:
    return json.loads(raw or "{}")
