"""One clustered document namespace in memory, for the tests of its upkeep
(`server/knowledge/app/vector_ivf_maintenance.py`): its copy rows, its centroid
generations and its state rows, behind the store functions the upkeep calls.

Every call counts; `crash_at` makes the call of that number raise `Crash` before it does
anything, as a process that stops there. With `lagging`, a split's moved-row delete is
only applied at `apply_deletes()`, as an asynchronous lightweight delete is applied
after it returns. `purge` deletes rows outside the clusters lease, as a purge does, with
the clusters they held recorded on the `recentre` row. After each call that writes, the
world checks that a reader finds every live key: by the generation the `generation` row
names, and by each generation a reader may still route by (the ones named since the last
`age()`, which stands for the hold after a switch passing), and a read of the copy as
one cluster finds a row of each. A written state row's stamps read `clock`, `STAMPED_AT`
unless a test moves it, and the keys it keeps hold the row's values before. The
centroids are stored under `MODEL`, and read under no other. A row added with
`retired=True` is of a retired version: a sample and a mean leave it out, as their
statements read live rows alone.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import numpy as np
import pytest

from server.core.ch import current_query_tag
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, methods, vector_centroids
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_ivf_maintenance
from server.knowledge.domain import vector_copy
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_recentre

ORG, NS, MODEL, DIM = "acme", "docs", "m1", 8
GEN = methods.GENERATION_SLOT
UPKEEP = methods.MAINTENANCE_SLOT
AGED_MS = 10**9
# What the store's clock stamps under a written row's stamp keys, and the `trained_at`
# of the generation a test serves.
STAMPED_AT = "2026-06-01 00:00:00.000"
SERVED_AT = "2026-01-01 00:00:00.000"

# (set, cluster, address, chunk, version)
Key = tuple[int, int, str, int, int]


class Crash(Exception):
    """The process stopped at this call."""


def unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v)


def blob(axis: int, n: int, *, seed: int, spread: float = 0.05) -> list[np.ndarray]:
    """`n` vectors around the unit vector of `axis`."""
    rng = np.random.default_rng(seed)
    centre = np.zeros(DIM, dtype=np.float32)
    centre[axis] = 1.0
    return [centre + rng.normal(0, spread, DIM).astype(np.float32) for _ in range(n)]


def mean_of(vectors: list[np.ndarray]) -> np.ndarray:
    """The mean of the unit vectors, as a re-centre or a split computes it."""
    return np.mean([unit(np.asarray(v, dtype=np.float64)) for v in vectors], axis=0)


class World:
    def __init__(self) -> None:
        self.copy: dict[Key, dict[str, Any]] = {}
        self.gens: dict[int, vector_centroids.Generation] = {}
        self.slots: dict[str, dict[str, Any]] = {}
        self.calls = 0
        self.tags: set[str] = set()  # the query tags the calls were made under
        self.crash_at = 0
        self.lease_free = True
        self.clock = STAMPED_AT  # what the store's clock stamps
        self.live: set[tuple[str, int, int]] = set()  # the keys a reader must find
        self.readers: dict[int, frozenset[int]] = {}  # generation → the ids it routes to
        self.deleted: list[str] = []  # the users whose rows were deleted, in order
        self.lagging = False
        self.other_deletes = 0  # the deletes of every generation but one sent
        self.pending: list[Key] = []  # the moved-row and rewritten-row deletes not applied
        self.rewrites_lagging = 0  # the rewritten-row deletes among them
        self.deletes: list[str] = []  # the addresses each purge's delete was sent for
        # the namespace's build, as a turn reads it under the lease
        self.state = vi.index_state(
            {"org": ORG, "namespace": NS, "method": vi.IVF, "build": vi.READY}
        )

    # --- building the namespace ---

    def add(
        self, uri: str, vector: np.ndarray, cid: int, *, user: str = "alice", **over: Any
    ) -> None:
        chunk = {
            "org": ORG,
            "namespace": NS,
            "embedding_model": MODEL,
            "source_uri": uri,
            "chunk_idx": 0,
            "doc_version": 1,
            "hidden": 0,
            "agent": "writer",
            "user_id": user,
            "session_id": "s1",
            "embed_input_sha256": "",
            "embedding": [float(x) for x in vector],
            "embedding_dim": DIM,
            "created_at": datetime(2026, 1, 2, 3, 4, 5),
        }
        [row] = vector_copy.copy_rows([chunk])
        row = {**row, "cid": cid, "band": 72, **over}
        self.copy[self._key(row)] = row
        self.live.add((uri, 0, 1))

    def serve(
        self, generation: int, ids: list[int], matrix: np.ndarray, *, members: bool = True
    ) -> None:
        """Write `generation` and name it in the `generation` row, as a generation whose
        centroids are the means of their rows (`OF_MEMBERS`) unless `members` is False."""
        rows = Counter(r["cid"] for r in self.copy.values())
        self.gens[generation] = vector_centroids.Generation(
            ids=np.asarray(ids, dtype=np.uint32),
            matrix=ivf.unit_rows(np.asarray(matrix, dtype=np.float32)),
            rows={c: rows.get(c, 0) for c in ids},
        )
        detail: dict[str, Any] = {"band": 72, "trained_at": SERVED_AT}
        if members:
            detail[vector_ivf_maintenance.OF_MEMBERS] = generation
        value = methods.generation_value(generation, f"t{generation}")
        self.slots[GEN] = {"value": value, "detail": detail, "age_ms": AGED_MS}
        self.readers = {generation: frozenset(ids)}

    def serving(self) -> int:
        return methods.generation_of(str(self.slots.get(GEN, {}).get("value") or ""))

    def age(self) -> None:
        """The hold after any switch passed: every row is old, and readers route by the
        serving generation alone."""
        for row in self.slots.values():
            row["age_ms"] = AGED_MS
        g = self.serving()
        self.readers = {g: frozenset(map(int, self.gens[g].ids))} if g in self.gens else {}

    # --- what the checks read ---

    @staticmethod
    def _key(row: dict[str, Any]) -> Key:
        return (
            int(row["set_id"]),
            int(row["cid"]),
            str(row["source_uri"]),
            int(row["chunk_idx"]),
            int(row["doc_version"]),
        )

    def cids_of(self) -> dict[tuple[str, int, int], list[int]]:
        out: dict[tuple[str, int, int], list[int]] = {}
        for k in self.copy:
            out.setdefault((k[2], k[3], k[4]), []).append(k[1])
        return out

    def check_readers(self) -> None:
        """Every live key has a row, and one in a cluster each reader probes: the fresh
        tier, or a cluster of the generation it routes by."""
        held = self.cids_of()
        lost = sorted(self.live - held.keys())
        assert lost == [], f"the copy holds no row of {lost[:3]}"
        for g, ids in self.readers.items():
            probed = ids | {0}
            lost = sorted(k for k in self.live if not probed & set(held.get(k, ())))
            assert lost == [], f"a reader by generation {g} misses {lost[:3]}"

    def vectors(self, cid: int) -> list[np.ndarray]:
        return [np.asarray(r["embedding"]) for r in self.copy.values() if r["cid"] == cid]

    # --- every call ---

    def _call(self) -> None:
        self.calls += 1
        self.tags.add(current_query_tag())
        if self.calls == self.crash_at:
            raise Crash(self.calls)

    def _wrote(self) -> None:
        self.check_readers()

    # --- the state rows ---

    async def read_slots(self, spec, slots, *, org=None, namespace=None, ch=None):
        self._call()
        return [
            {"org": ORG, "namespace": NS, "slot": s, **self.slots[s]}
            for s in slots
            if s in self.slots
        ]

    async def build_state(self, spec, org, namespace, scope="", *, ch=None):
        self._call()
        return self.state

    async def write_slot(
        self, spec, org, namespace, slot, value, *, detail, keep=(), stamp=(), actor, ch=None
    ):
        self._call()
        before = (self.slots.get(slot) or {}).get("detail") or {}
        kept = {k: before[k] for k in keep if before.get(k)}
        written = kept | json.loads(detail) | dict.fromkeys(stamp, self.clock)
        self.slots[slot] = {"value": value, "detail": written, "age_ms": 0}
        if slot == GEN and value:
            g = methods.generation_of(value)
            self.readers[g] = frozenset(map(int, self.gens[g].ids))
        self._wrote()

    # --- the centroids ---

    async def write_generation(
        self, org, namespace, cls, scope, *, model, generation, ids, matrix, rows, seed, ch=None
    ):
        self._call()
        ids = np.asarray(ids, dtype=np.uint32)
        self.gens[generation] = vector_centroids.Generation(
            ids=ids,
            matrix=np.asarray(matrix, dtype=np.float32),
            rows=dict(zip(map(int, ids), rows, strict=True)),
        )

    async def read_generation(self, org, namespace, cls, scope, *, model, generation, ch=None):
        self._call()
        return self.gens.get(generation) if model == MODEL else None

    async def latest_generation(self, org, namespace, cls, scope, *, ch=None):
        self._call()
        return max(self.gens, default=0)

    async def has_generation(self, org, namespace, cls, scope, generation, *, ch=None):
        self._call()
        return generation in self.gens

    async def delete_generations_below(
        self, org, namespace, cls, scope, *, generation, keep=0, ch=None
    ):
        self._call()
        self.gens = {g: v for g, v in self.gens.items() if g >= generation or g == keep}

    async def delete_other_generations(self, org, namespace, cls, scope, *, generation, ch=None):
        self._call()
        self.other_deletes += 1
        self.gens = {g: v for g, v in self.gens.items() if g == generation}

    async def delete_generation(self, org, namespace, cls, scope, *, generation, ch=None):
        self._call()
        self.gens.pop(generation, None)

    async def generation_span(self, org, namespace, cls, scope, *, ch=None):
        self._call()
        return min(self.gens, default=0), max(self.gens, default=0)

    # --- the copy ---

    async def cluster_sizes(self, org, namespace, *, model, ch=None):
        self._call()
        return dict(Counter(k[1] for k in self.copy))

    async def sample_clusters(self, org, namespace, *, model, dim, ids, per, seed, ch=None):
        self._call()
        taken: Counter[int] = Counter()
        found = []
        for r in self.copy.values():
            if ids[0] <= r["cid"] <= ids[1] and taken[r["cid"]] < per:
                taken[r["cid"]] += 1
                found.append((r["cid"], r["embedding"]))
        return np.asarray([v for _, v in found], dtype=np.float16).reshape(-1, DIM), np.asarray(
            [c for c, _ in found], dtype=np.uint32
        )

    async def rewrite_rows(self, org, namespace, *, model, ids, after, rows, ch=None):
        self._call()
        lo, hi = ids
        keyed = sorted(k for k in self.copy if not lo <= k[1] <= hi)
        return [dict(self.copy[k]) for k in keyed if k > tuple(after)][:rows]

    async def rewritten_keys(self, org, namespace, *, model, ids, keys, ch=None):
        self._call()
        lo, hi = ids
        held = {(k[0], k[2], k[3], k[4]) for k in self.copy if lo <= k[1] <= hi}
        return {k for k in keys if (k[0], k[2], k[3], k[4]) in held}

    async def rewrites_unapplied(self, org, namespace, *, ch=None):
        self._call()
        return self.rewrites_lagging

    async def insert_copy_rows(self, rows, *, ch=None):
        self._call()
        for r in rows:
            self.copy[self._key(r)] = dict(r)
        self._wrote()

    async def delete_rewritten(self, org, namespace, *, model, keys, wait=False, ch=None):
        """Applied at once, or with `lagging` once a delete waits: a table's mutations
        are applied in order."""
        self._call()
        self.pending += [tuple(k) for k in keys]
        if wait or not self.lagging:
            self.apply_deletes()
        else:
            self.rewrites_lagging += 1

    async def held_keys(self, org, namespace, *, model, keys, ch=None):
        self._call()
        return {tuple(k) for k in keys if tuple(k) in self.copy}

    async def unheld_copies(self, org, namespace, *, model, cid, to, ch=None):
        self._call()
        held = {(k[0], k[2], k[3], k[4]) for k in self.copy if k[1] == cid}
        copied = sorted((k[0], k[2], k[3], k[4]) for k in self.copy if k[1] == to)
        return [key for key in copied if key not in held]

    async def split_sample(self, org, namespace, *, model, cid, rows, ch=None):
        self._call()
        live = [
            r["embedding"] for r in self.copy.values() if r["cid"] == cid and not r.get("retired")
        ]
        return np.asarray(live[:rows], dtype=np.float16)

    @staticmethod
    def _nearer_b(row: dict[str, Any], centres: tuple[np.ndarray, np.ndarray]) -> bool:
        v = unit(np.asarray(row["embedding"], dtype=np.float64))
        a, b = (unit(np.asarray(c, dtype=np.float64)) for c in centres)
        return float(v @ b) > float(v @ a)

    async def copy_side_b(self, org, namespace, *, model, cid, to, centres, ch=None):
        self._call()
        for r in [r for r in self.copy.values() if r["cid"] == cid]:
            if self._nearer_b(r, centres):
                moved = {**r, "cid": to}
                self.copy[self._key(moved)] = moved
        self._wrote()

    def _means(self, rows: list[dict[str, Any]]) -> dict[int, copy_repo.Mean]:
        by: dict[int, list[np.ndarray]] = {}
        for r in rows:
            if not r.get("retired"):
                by.setdefault(int(r["cid"]), []).append(np.asarray(r["embedding"]))
        return {c: (len(vs), mean_of(vs).astype(np.float32)) for c, vs in by.items()}

    async def split_means(self, org, namespace, *, model, cid, to, centres, ch=None):
        self._call()
        return self._means(
            [
                r
                for r in self.copy.values()
                if r["cid"] == to or (r["cid"] == cid and not self._nearer_b(r, centres))
            ]
        )

    async def moved_keys(self, org, namespace, *, model, to, after, rows, ch=None):
        self._call()
        keys = sorted((k[0], k[2], k[3], k[4]) for k in self.copy if k[1] == to)
        return [k for k in keys if k > tuple(after)][:rows]

    async def delete_moved(self, org, namespace, *, model, cid, keys, wait=False, ch=None):
        self._call()
        self.pending += [(s, cid, u, i, v) for s, u, i, v in keys]
        if wait or not self.lagging:
            self.apply_deletes()

    def apply_deletes(self) -> None:
        for k in self.pending:
            self.copy.pop(k, None)
        self.pending, self.rewrites_lagging = [], 0
        self._wrote()

    async def delete_copies(self, org, namespace, *, model, cid, ch=None):
        self._call()
        self.copy = {k: r for k, r in self.copy.items() if k[1] != cid}
        self._wrote()

    # --- a re-centre's reads: `{"uid": ...}` names a user's rows ---

    def _erased(self, params: dict[str, Any]) -> Callable[[dict[str, Any]], bool]:
        if "uid" in params:
            return lambda r: r["user_id"] == params["uid"]
        return lambda r: False  # a re-centre of the clusters' live rows: none is left out

    async def erased_namespaces(self, org, *, where, params, ch=None):
        self._call()
        hit = any(map(self._erased(params), self.copy.values()))
        return [(NS, MODEL)] if hit else []

    async def touched_clusters(self, org, namespace, *, model, where, params, ch=None):
        self._call()
        erased = self._erased(params)
        return sorted({int(r["cid"]) for r in self.copy.values() if r["cid"] and erased(r)})

    async def survivor_means(self, org, namespace, *, model, cids, where, params, rows, ch=None):
        self._call()
        erased = self._erased(params)
        return self._means(
            [r for r in self.copy.values() if r["cid"] in set(cids) and not erased(r)]
        )

    async def delete_user(self, namespace: str, model: str, user: str) -> int:
        self._call()
        gone = [k for k, r in self.copy.items() if r["user_id"] == user]
        for k in gone:
            del self.copy[k]
        self.live -= {(k[2], k[3], k[4]) for k in gone}
        self.deleted.append(user)
        self._wrote()
        return len(gone)

    # --- a delete outside the clusters lease ---

    async def purge(self, uri: str, *, written_back: Callable[[], None] | None = None) -> None:
        """Delete the rows of `uri`, as a purge of its versions does: through
        `vector_recentre.delete_recorded`, with the world as its client. `written_back`
        runs after the first delete, as a copy that read a row before it and committed
        after it."""

        async def delete() -> None:
            self._call()
            self.copy = {k: r for k, r in self.copy.items() if k[2] != uri}
            self.live = {k for k in self.live if k[0] != uri}
            self._wrote()
            self.deletes.append(uri)
            if written_back is not None and self.deletes.count(uri) == 1:
                written_back()

        await vector_recentre.delete_recorded(
            ORG, NS, delete, where="source_uri = {uri:String}", params={"uri": uri}, ch=self
        )

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        """The clusters a purge's rows hold (`vector_recentre.CLUSTERS_HELD`)."""
        self._call()
        return {"cids": sorted({k[1] for k in self.copy if k[2] == params["uri"] and k[1]})}

    @asynccontextmanager
    async def lease(self, org: str, namespace: str, *, wait_s: float = 0.0):
        self._call()
        yield self.lease_free

    @asynccontextmanager
    async def recentre_lease(self, org: str, namespace: str):
        self._call()
        yield True


_STORE = (
    "cluster_sizes",
    "sample_clusters",
    "rewrite_rows",
    "rewritten_keys",
    "rewrites_unapplied",
    "insert_copy_rows",
    "delete_rewritten",
    "held_keys",
    "unheld_copies",
    "split_sample",
    "copy_side_b",
    "split_means",
    "moved_keys",
    "delete_moved",
    "delete_copies",
    "erased_namespaces",
    "touched_clusters",
    "survivor_means",
)
_CENTROIDS = (
    "write_generation",
    "read_generation",
    "latest_generation",
    "has_generation",
    "delete_generations_below",
    "delete_other_generations",
    "delete_generation",
    "generation_span",
)


def install(monkeypatch: pytest.MonkeyPatch, w: World) -> World:
    for name in ("read_slots", "write_slot", "build_state"):
        monkeypatch.setattr(index_state, name, getattr(w, name))
    for name in _CENTROIDS:
        monkeypatch.setattr(vector_centroids, name, getattr(w, name))
    for name in _STORE:
        monkeypatch.setattr(copy_repo, name, getattr(w, name))
    monkeypatch.setattr(vector_ivf_maintenance, "clusters_lease", w.lease)
    monkeypatch.setattr(vector_recentre, "lease", w.recentre_lease)
    return w
