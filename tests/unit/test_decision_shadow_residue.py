"""The residue of a decision purge in a namespace's derived shadow
(docs/architecture/decision-lineage.md, "Residue in the derived shadow"): a purge that took
a decision's rows under the namespace's name alone (a build that read no other name, or one
confirmed before the purge took both names) wrote the key's edges `deleted` and left the
rows a labelled write stored in the shadow. The lineage worker's pass finds such a row by
the shadow's history and the key's edges, read on clickhouse-local, and purges it there as
the purge of both names would, over fakes of the purge, the head read and the audit: a key
with an edge standing, one a decision move wrote `deleted` with no mark, another
incarnation's and a row written in the last hour are no residue; a served row a person
stands behind stays unless a provider's terms or the orphaned purge took the decision; a
served row whose author is not read waits; a purge is put off while the mutation tables are
behind, goes over the head version the pass judged and leaves a key written since; each head
the purge took is audited under its row's label; the page's cursor and the leg's schedule; a
purge of the cascade, the expiry or a move that keeps a row there marks its edges with why,
and the turn keeps a restored row while it is served, takes it once it is tombstoned,
rejected or gone, and takes one whose pin was removed; a key whose head there is a move's
tombstone is judged by its row under the namespace's name where the memory lives on there,
and otherwise as a delete's tombstone; a key one of whose causes is an erasure loses its
lineage links and its `deleted` edges, no other edge, once its rows are gone from both
names, at a later turn, through the keys an erasure's keep marked, where their delete
failed, and none while a row of it stands under either name or the mutation tables are
behind."""

from __future__ import annotations

import time
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import audit_label, leases, org_registry
from server.core import ch as ch_mod
from server.core.hashing import sha256_value
from server.core.naming import shadow_of
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_cascade as dc
from server.memory.app import (
    decision_cascade_acts,
    decision_lineage,
    decision_lineage_links,
    decision_moves,
    decision_purge,
    decision_rederive,
    decision_residue,
    decision_versions_read,
)
from server.memory.domain.decision_rederive import PENDING
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    EXTRACTOR_AGENT,
    EXTRACTOR_WRITER,
    MOVED_CAUSE,
    ORPHANED_CAUSE,
    RESTORED,
    LineageEdge,
)
from server.memory.store import decision_sources
from server.memory.store.decision_rederivations import Rederivation
from server.observability import audit
from server.settings import settings
from server.workers import pass_context
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "acme", "eng"
SHADOW = shadow_of(NS)
M1, M2, M3, M4, M5, M6, M7, M9 = (f"00000000-0000-0000-0000-0000000000a{i}" for i in "12345679")
# a version written long before any pass: the writer's clock in nanoseconds
OLD = 1_700_000_000_000_000_000
# when a move stored a row of the shadow under the namespace's name
MOVED_AT = datetime(2026, 1, 1, tzinfo=UTC)
# the real reads and purge the harness fakes, for the cases that run them
CONTENT_AUTHORS_OF = decision_lineage.content_authors_of
PURGE_KEYS = decision_purge.purge_keys


def _version(
    key: str,
    memory_id: str,
    *,
    namespace: str = SHADOW,
    version: int = OLD,
    actor: str = "",
    sha: str = "",
) -> str:
    """A memory version of `key`, not redacted (its statement ends in `NULL)`, which a
    fake redaction turns into `now())`)."""
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, value, version, memory_id, source_trace, actor,"
        f" content_sha256, redacted_at) VALUES ('{ORG}', '{namespace}', '{EXTRACTOR_AGENT}',"
        f" '-', '-', '{key}', 'decision', 'Decided.', {version}, '{memory_id}', '', '{actor}',"
        f" '{sha}', NULL)"
    )


def _edge(
    key: str,
    memory_id: str,
    *,
    state: str = "deleted",
    cause: str = "retention",
    uri: str = "",
    docs: str = "docs",
    kept_by: str = "",
    version: int = 4,
) -> str:
    """An edge of `key` under NS: by default the address-less row a purge's confirm
    writes."""
    return (
        "INSERT INTO loom.decision_sources (org, namespace, agent, user_id, session_id,"
        " memory_key, doc_namespace, source_uri, memory_id, origin, item_type, state, cause,"
        f" kept_by, version) VALUES ('{ORG}', '{NS}', '{EXTRACTOR_AGENT}', '-', '-', '{key}',"
        f" '{docs}', '{uri}', '{memory_id}', 'meeting', 'meeting_notes', '{state}', '{cause}',"
        f" '{kept_by}', {version})"
    )


def _residue(key: str, memory_id: str, cause: str = "retention") -> tuple[str, str]:
    """A key a purge of NS's name alone confirmed while its row stayed in the shadow."""
    return _version(key, memory_id), _edge(key, memory_id, cause=cause)


def _row(key: str, memory_id: str, **over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        org=ORG,
        namespace=SHADOW,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=memory_id,
        version=OLD,
        status="active",
        tombstoned_at=None,
        source_trace="",
        actor="",
        pinned=False,
        verified_by="",
        verified_sha256="",
        content_sha256="sha",
        value="Decided.",
        value_truncated=False,
        tags=["decision"],
        label_set_id=7,
        reach_removed=[],
        input_namespaces=[],
    )
    base.update(over)
    return SimpleNamespace(**base)


async def _drop_history(ch: Any, names: Any) -> None:
    """The memory versions of the keys `names` deleted from a kept clickhouse-local, as a
    purge's history mutation deletes them once it ends."""
    listed = ", ".join(f"'{name}'" for name in names)
    await ch.execute(
        f"ALTER TABLE loom.memory_versions DELETE WHERE memory_key IN ({listed})"
        " SETTINGS mutations_sync = 2"
    )


class _Clock:
    """The pass's wall and monotonic clocks (`decision_cascade.time`)."""

    def __init__(self) -> None:
        self.wall = OLD / 10**9 + 86400.0
        self.mono = 0.0

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono


class _Pass:
    """One namespace's turn of the lineage worker over the shadow's history and the key's
    edges on clickhouse-local, the backfill and the cascade's candidates standing in for
    none, and fakes of what the pass reads of the heads (`heads` in the shadow, `here`
    under the namespace's name) and authors, of the purge under the key's other name and
    of both names, of the derived purge, of the redaction of a version and of the audit it
    writes. `moved`: the keys whose head a write moved since the pass read it, which the
    purge under the key's other name leaves out of its group, unconfirmed, and the purge of
    both names answers with HeadsMoved; `stuck`: those whose rows the purge leaves (a busy
    fence), under the key's other name, unconfirmed; `raising`: those whose purge raises
    once their rows are gone; `derived_rows`: those with rows derived from them, which the
    derived purge takes and audits, unless they are of `derived_left`, which it leaves;
    `linked`: the keys and memory ids of each lineage link erase, which leaves out the
    keys of `links_left` (a busy lease)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *rows: str) -> None:
        self.local = LocalCH(ddl("memory_versions"), ddl("decision_sources"), *rows)
        self.clock = _Clock()
        self.heads: dict[str, SimpleNamespace] = {}
        self.here: dict[str, SimpleNamespace] = {}
        self.here_reads: list[list[str]] = []
        self.purged_both: list[tuple[list[str], str, dict[str, int]]] = []
        self.authors: dict[str, str] = {}
        self.author_reads: list[list[str]] = []
        self.purged: list[list[str]] = []
        self.held: list[dict[str, int]] = []
        self.audited: list[dict[str, Any]] = []
        self.pages: list[str] = []  # the `after` of each page read
        self.moved: set[str] = set()
        self.stuck: set[str] = set()
        self.raising: set[str] = set()
        self.derived: list[tuple[list[str], str, list[str], set[str]]] = []
        self.derived_rows: set[str] = set()
        self.derived_left: set[str] = set()
        self.redacted: list[tuple[tuple[str, ...], list[int]]] = []
        self.failures: list[str] = []
        self.linked: list[tuple[list[str], dict[str, str]]] = []
        self.links_left: set[str] = set()
        self.stop_at_authors = False
        self.behind = False
        page_read = decision_sources.shadow_keys

        async def shadow_keys(org: str, ns: str, limit: int, **kw: Any) -> Any:
            self.pages.append(kw.get("after", ""))
            return await page_read(org, ns, limit, **kw)

        async def backfill(org: str, ns: str, *, after: str = "") -> dc.Backfill:
            return dc.Backfill(0, 0, "")

        async def cascade(org: str, ns: str, doc_nss: Any, counts: Any) -> dc.SweepResult:
            return dc.SweepResult()

        @asynccontextmanager
        async def lease(name: str, **kw: Any) -> AsyncIterator[None]:
            yield None

        async def rows_under_other_name(identities: Any) -> Any:
            return {i: self.heads[i[5]] for i in identities if i[5] in self.heads}

        async def rows_here(identities: Any, **kw: Any) -> Any:
            assert kw == {"sequential": True, "include_tombstoned": True}
            assert {i[1] for i in identities} == {NS}
            self.here_reads.append([i[5] for i in identities])
            return {i: self.here[i[5]] for i in identities if i[5] in self.here}

        async def content_authors_of(org: str, ns: str, rows: Any) -> dict[str, str]:
            self.author_reads.append([r.memory_key for r in rows])
            if self.stop_at_authors:
                ctx = pass_context.current()
                assert ctx is not None
                ctx.stopped.set()
            return {
                r.memory_key: self.authors[r.memory_key]
                for r in rows
                if r.memory_key in self.authors
            }

        async def purge_other_name(org: str, keys: Any, **kw: Any) -> list[Any]:
            # a key whose head moved since is left out of the group and not answered
            names = [k[4] for k in keys if k[4] not in self.moved]
            self.purged.append(names)
            self.held.append(dict(kw.get("held_at") or {}))
            gone = [name for name in names if name not in self.stuck]
            for name in gone:
                self.heads.pop(name, None)
            # the rows there go; the key's `deleted` edges stay
            if isinstance(self.local, LocalCH):
                self.local.setup = [
                    st
                    for st in self.local.setup
                    if not (
                        st.startswith("INSERT INTO loom.memory_versions")
                        and any(f"'{name}'" in st for name in gone)
                    )
                ]
            elif gone:
                await _drop_history(self.local, gone)
            if self.raising & set(names):
                raise RuntimeError("the purge's last step failed")
            return [k for k in keys if k[4] in gone]

        async def purge_keys(org: str, keys: Any, **kw: Any) -> list[Any]:
            assert kw["both_names"] and kw["lineage"] and kw["identity"] == EXTRACTOR_WRITER
            names = [k[4] for k in keys]
            if moved := sorted(self.moved & set(names)):
                raise decision_purge.HeadsMoved(moved)
            self.purged_both.append((names, kw["cause"], dict(kw["held_at"])))
            there = kw.get("held_there") or {}
            # a head in the shadow at another version than the one held stays, unconfirmed
            left = {
                n
                for n in names
                if n in self.stuck
                or (n in self.heads and n in there and int(self.heads[n].version) != there[n])
            }
            for name in names:
                self.here.pop(name, None)
                if name not in left:
                    self.heads.pop(name, None)
            return [k for k in keys if k[4] not in left]

        async def purge_derived_of(batch: Any, keys: Any, **kw: Any) -> set[str]:
            heads = [k for k in keys if k in batch.heads]
            self.derived.append((list(keys), kw["cause"], heads, set(kw["purging"])))
            batch.subjects += [
                {"action": "deleted", "reason": f"derived_from:{kw['cause']}", "of": k}
                for k in heads
                if k in self.derived_rows and k not in self.derived_left
            ]
            return set(keys) - self.derived_left

        async def redact_versions(org: str, key: Any, versions: Any, **kw: Any) -> Any:
            assert kw["redacted_by"] == CASCADE_ACTOR
            self.redacted.append((tuple(key), sorted(versions)))
            self.local.setup = [
                st.removesuffix("NULL)") + "now())"
                if st.startswith("INSERT INTO loom.memory_versions")
                and any(f", {v}, '" in st for v in versions)
                else st
                for st in self.local.setup
            ]
            return decision_purge._Redacted(0, 0)

        async def emit_many(event_type: str, **kw: Any) -> None:
            self.audited += [{"event": event_type, **s} for s in kw["subjects"]]

        async def erase_purged(org: str, ns: str, keys: Any, ids: Any, **kw: Any) -> list[str]:
            self.linked.append((list(keys), dict(ids)))
            return [k for k in keys if k not in self.links_left]

        async def mutations_behind() -> bool:
            return self.behind

        monkeypatch.setattr(ch_mod, "get_client", lambda: self.local)
        monkeypatch.setattr(decision_sources, "shadow_keys", shadow_keys)
        monkeypatch.setattr(dc, "backfill_namespace", backfill)
        monkeypatch.setattr(dc, "cascade_namespace", cascade)
        monkeypatch.setattr(dc, "_SEEN", OrderedDict())
        monkeypatch.setattr(dc, "time", self.clock)
        monkeypatch.setattr(leases, "cluster_lease", lease)
        monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
        monkeypatch.setattr(settings, "decision_cascade_enabled", True)
        monkeypatch.setattr(decision_purge, "rows_under_other_name", rows_under_other_name)
        monkeypatch.setattr(decision_purge, "purge_other_name", purge_other_name)
        monkeypatch.setattr(decision_purge, "purge_keys", purge_keys)
        monkeypatch.setattr(decision_residue, "memory_rows_by_identity_keys", rows_here)
        monkeypatch.setattr(decision_purge, "mutations_behind", mutations_behind)
        monkeypatch.setattr(decision_purge, "_redact_versions", redact_versions)
        monkeypatch.setattr(decision_cascade_acts, "purge_derived_of", purge_derived_of)
        monkeypatch.setattr(decision_lineage, "content_authors_of", content_authors_of)
        monkeypatch.setattr(audit, "emit_many", emit_many)
        monkeypatch.setattr(decision_lineage_links, "erase_purged", erase_purged)

    def head(self, key: str, memory_id: str, **over: Any) -> SimpleNamespace:
        self.heads[key] = _row(key, memory_id, **over)
        self.authors.setdefault(key, SYNC_WORKER_ACTOR)
        return self.heads[key]

    def moved_here(self, key: str, memory_id: str, **over: Any) -> SimpleNamespace:
        """`key`'s head in the shadow a move's tombstone, and its row under the namespace's
        name, where the move stored the memory with id `memory_id`."""
        self.head(key, memory_id, tombstoned_at=MOVED_AT, source_trace=SUPERSEDED_TRACE)
        self.here[key] = _row(key, memory_id, **({"namespace": NS, "version": OLD + 1} | over))
        return self.here[key]

    async def run(self, namespace: str = NS) -> Counter[str]:
        counts: Counter[str] = Counter()
        ctx = pass_context.begin(dc.WORKER)
        try:
            await dc.sweep_namespace(ORG, namespace, ("docs",), counts, [])
        finally:
            self.failures += [what for what, _cls, _line in ctx.failures]
            pass_context.clear()
        return counts


def _purge_of_both_names(monkeypatch: pytest.MonkeyPatch, world: _Pass, ch: KeptCH) -> None:
    """The turn's world on `ch`, with the real purge of both names over fakes of its
    deletes under the namespace's name and under the shadow's (which takes the keys'
    history there) and its pages' focus, its lineage link erase the turn's."""

    async def purge_group(org: str, ns: str, identity: Any, group: Any, **kw: Any) -> list[str]:
        for name in group:
            world.here.pop(name, None)
        return list(group)

    async def purge_there(org: str, ns: str, identity: Any, done: Any, **kw: Any) -> list[str]:
        for name in done:
            world.heads.pop(name, None)
        if done:
            await _drop_history(ch, done)
        return list(done)

    async def nothing(*args: Any, **kw: Any) -> None:
        return None

    world.local = ch  # type: ignore[assignment]
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(decision_purge, "purge_keys", PURGE_KEYS)
    monkeypatch.setattr(decision_purge, "_purge_group", purge_group)
    monkeypatch.setattr(decision_purge, "_purge_other_name", purge_there)
    monkeypatch.setattr(decision_purge, "_focus_resting", nothing)


def _delete_fails_once(monkeypatch: pytest.MonkeyPatch, name: str) -> list[list[str]]:
    """A delete of edges (`decision_sources.<name>`: `delete_at_read`, the residue pass's,
    or `_delete_keys`, an erasure's confirm) failing at its first call, as a DELETE a
    replica does not take fails, and running at each call after; answers the keys of
    each call."""
    real = getattr(decision_sources, name)
    calls: list[list[str]] = []

    async def delete(org: str, edges: Any, *args: Any, **kw: Any) -> Any:
        calls.append(sorted({e.key[4] for e in edges}))
        if len(calls) == 1:
            raise RuntimeError("the edges' delete failed")
        return await real(org, edges, *args, **kw)

    monkeypatch.setattr(decision_sources, name, delete)
    return calls


def _erase_recorded(monkeypatch: pytest.MonkeyPatch, world: _Pass) -> list[list[str]]:
    """A fake of the delete of the `deleted` edges of some keys
    (`decision_purge.erase_edges`) on the turn's clickhouse-local: answers the keys of
    each call."""
    erased: list[list[str]] = []

    async def erase_edges(org: str, keys: Any) -> list[Any]:
        names = [k[4] for k in keys]
        erased.append(names)
        world.local.setup = [
            st
            for st in world.local.setup
            if not (
                st.startswith("INSERT INTO loom.decision_sources")
                and any(f"'{name}'" in st for name in names)
            )
        ]
        return list(keys)

    monkeypatch.setattr(decision_purge, "erase_edges", erase_edges)
    return erased


async def _edge_states(key: Any) -> list[str]:
    """The states of `key`'s edges as stored."""
    return [e.state for e in (await decision_sources.edges_of_decisions(ORG, [key])).get(key, [])]


async def test_a_pass_purges_the_rows_a_purge_of_the_namespace_s_name_left_in_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge wrote the key's one edge `deleted`, address-less, and left the row a
    labelled write stored in the shadow, served, with no one behind it. Fails when no pass
    takes that row: the decision's text stays served to the shadow's readers, and its
    history and copies stay, after its document was removed for privacy."""
    world = _Pass(
        monkeypatch,
        _version("decision:k1", M1),
        _edge("decision:k1", M1, state="deleted", cause="retention"),
    )
    world.heads["decision:k1"] = _row("decision:k1", M1)
    world.authors["decision:k1"] = SYNC_WORKER_ACTOR
    counts = await world.run()
    assert world.purged == [["decision:k1"]]
    assert world.held == [{"decision:k1": OLD}]
    assert counts["deleted"] == 1
    [subject] = world.audited
    assert subject["event"] == "decision.cascade"
    assert (subject["memory_id"], subject["action"], subject["reason"]) == (
        M1,
        "deleted",
        "source_removed:retention",
    )


async def test_a_key_is_residue_only_while_every_edge_is_the_purge_of_its_row() -> None:
    """The page names each extractor key of the shadow, in key order from the cursor, with
    its newest version and its edges under the namespace. Fails when a key with an edge
    still standing (the cascade judges its row there), one a decision move wrote `deleted`
    with no mark (the decision lives on where it moved), one whose `deleted` edges name
    another incarnation, one with no edge, or one written in the last hour (its edges may be
    on their way) reads as residue, when a key whose purge kept its row there for a person's
    restore (`kept_by`: the cascade's keep beside a purge of the namespace's name) reads
    without that restore, or when rows of the namespace's own name or of another org join
    the page."""
    recent = decision_residue.time.time_ns()
    local = LocalCH(
        ddl("memory_versions"),
        ddl("decision_sources"),
        _version("decision:k0", M1),
        _edge("decision:k0", M1, kept_by="restored"),
        _edge("decision:k0", M1, docs="chat"),
        *_residue("decision:k1", M1),
        *_residue("decision:k2", M2),
        _edge("decision:k2", M2, state="live", cause="", uri="b.md"),
        *_residue("decision:k3", M3, cause=MOVED_CAUSE),
        _version("decision:k4", M4),
        _edge("decision:k4", M9),
        _version("decision:k5", M5),
        _version("decision:k6", M6, version=recent),
        _edge("decision:k6", M6),
        _version("decision:k7", M9, version=OLD - 5),
        *_residue("decision:k7", M7),
        _edge("decision:k7", M7, cause="rolling_expired", docs="chat"),
        _version("decision:k8", M1, namespace=NS),
        _edge("decision:k8", M1),
        _version("decision:k9", M1).replace(f"'{ORG}'", "'other'"),
    )
    page = await decision_sources.shadow_keys(ORG, NS, 10, ch=local)
    assert [k.memory_key for k in page] == [f"decision:k{i}" for i in range(8)]
    by_key = {k.memory_key: k for k in page}
    assert by_key["decision:k7"].memory_id == M7 and by_key["decision:k7"].version == OLD
    assert by_key["decision:k2"].standing_edges == 1
    assert sorted(by_key["decision:k7"].purges) == [
        (M7, "retention", ""),
        (M7, "rolling_expired", ""),
    ]
    assert sorted(by_key["decision:k0"].purges) == [
        (M1, "retention", ""),
        (M1, "retention", "restored"),
    ]
    settled = recent - decision_residue.SETTLE_NS
    causes = {k.memory_key: decision_residue.residue_cause(k, settled) for k in page}
    assert causes == {
        "decision:k0": decision_residue.Residue("retention", restored=True, erased=False),
        "decision:k1": decision_residue.Residue("retention", restored=False, erased=False),
        "decision:k2": None,
        "decision:k3": None,
        "decision:k4": None,
        "decision:k5": None,
        "decision:k6": None,
        "decision:k7": decision_residue.Residue("rolling_expired", restored=False, erased=False),
    }
    cut = await decision_sources.shadow_keys(ORG, NS, 2, ch=local)
    assert [k.memory_key for k in cut] == ["decision:k0", "decision:k1"]
    rest = await decision_sources.shadow_keys(ORG, NS, 10, after="decision:k5", ch=local)
    assert [k.memory_key for k in rest] == ["decision:k6", "decision:k7"]


async def test_a_row_a_person_stands_behind_stays_unless_the_terms_took_the_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each residue row is judged as the cascade judges a decision's row in the shadow.
    Fails when a served row a person pinned is purged under a privacy cause, when one is
    kept under a provider's terms or the orphaned purge, when a served row whose author
    was not read is purged (the frozen rule is never guessed), when a tombstone or a key
    whose history alone is left waits for an author, or when a key whose head was not read
    is audited (its head went at an earlier pass, which audited it)."""
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1),
        *_residue("decision:k2", M2, cause="rolling_expired"),
        *_residue("decision:k3", M3, cause=ORPHANED_CAUSE),
        *_residue("decision:k4", M4),
        *_residue("decision:k5", M5),
        *_residue("decision:k6", M6),
    )
    world.head("decision:k1", M1, pinned=True)
    world.head("decision:k2", M2, pinned=True)
    world.head("decision:k3", M3, pinned=True)
    world.head("decision:k4", M4)
    world.authors.pop("decision:k4")
    gone = world.head("decision:k5", M5, tombstoned_at=datetime(2026, 1, 1, tzinfo=UTC))
    world.authors.pop("decision:k5")
    counts = await world.run()
    assert [(keys, cause) for keys, cause, _, _ in world.derived] == [
        (["decision:k2"], "rolling_expired")
    ]
    assert world.redacted == []  # the pinned row's history holds no text the extractor wrote
    assert world.purged == [["decision:k2", "decision:k3", "decision:k5", "decision:k6"]]
    assert world.held == [{"decision:k2": OLD, "decision:k3": OLD, "decision:k5": OLD}]
    assert world.author_reads == [["decision:k1", "decision:k2", "decision:k3", "decision:k4"]]
    assert [s["memory_id"] for s in world.audited] == [M2, M3, gone.memory_id]
    assert [s["reason"] for s in world.audited] == [
        "source_removed:rolling_expired",
        f"source_removed:{ORPHANED_CAUSE}",
        "source_removed:retention",
    ]
    assert counts["deleted"] == 3
    # Neither the kept row nor the one whose author was not read holds the leg behind:
    # the next turn comes with the forced interval.
    await world.run()
    assert world.pages == [""]
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    await world.run()
    assert world.pages == ["", ""] and len(world.purged) == 1


async def test_a_restored_row_stays_while_served_and_goes_once_deleted_or_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four keys whose purge kept their row in the shadow for a person's restore and
    marked their edges so. Since then the person deleted one row and rejected another, a
    third is served still, and the fourth's head went, its history left. Fails when a
    marked key is left whatever its row became: the tombstone, the rejected row and the
    history keep the text of the removed document in the shadow, where no later pass
    finds them (no candidate arm selects a key whose edges all read `deleted`), while the
    cascade purges such a row under a privacy cause; or when the served row is purged, or
    waits on an author read rather than stays, its history losing what the extractor
    wrote there as any row kept under a privacy cause does."""
    rows = [
        st
        for i, memory_id in ((1, M1), (2, M2), (4, M4))
        for st in (
            _version(f"decision:k{i}", memory_id),
            _edge(f"decision:k{i}", memory_id, kept_by=RESTORED),
        )
    ]
    world = _Pass(
        monkeypatch,
        *rows,
        _version("decision:k3", M3, version=OLD - 1, actor=SYNC_WORKER_ACTOR, sha=MINED),
        _version("decision:k3", M3, actor=SYNC_WORKER_ACTOR, sha=KEPT),
        _edge("decision:k3", M3, kept_by=RESTORED),
    )
    deleted = world.head("decision:k1", M1, tombstoned_at=datetime(2026, 1, 1, tzinfo=UTC))
    rejected = world.head("decision:k2", M2, status="rejected")
    world.head("decision:k3", M3, content_sha256=KEPT, value="Decided pin.")
    for key in ("decision:k1", "decision:k2", "decision:k3"):
        world.authors.pop(key)
    counts = await world.run()
    assert world.purged == [["decision:k1", "decision:k2", "decision:k4"]]
    assert world.author_reads == []
    assert world.redacted == [((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k3"), [OLD - 1])]
    assert [s["memory_id"] for s in world.audited] == [deleted.memory_id, rejected.memory_id]
    assert [s["reason"] for s in world.audited] == ["source_removed:retention"] * 2
    assert counts["deleted"] == 2 and "decision:k3" in world.heads


async def test_a_key_whose_head_there_is_a_move_s_tombstone_is_judged_where_it_lives_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keys whose head in the shadow is a move's tombstone (`superseded:label`): a
    declassify, a copy or a keyed write stored the row under the namespace's name. Where
    that name holds a row with the tombstone's memory id, the memory lives on there, and
    that row is judged in place of the tombstone: pinned (k1), or restored and marked so
    (k2), it stays, and with nothing freezing it (k6), or tombstoned there (k7), it goes
    with the key's rows under both names. Where the name
    holds no such row, none at all (k4) or another incarnation's (k5), a purge of the name
    alone took the memory after the move, and the tombstone is a delete's, taken with the
    history under it, as the plain residue row k3 is. Fails when the pass leaves every
    move's tombstone as it is: the decision's text stays in the shadow's history of k4 and
    k5 for good, and k6 stays served though nothing freezes it; or when it takes the
    tombstone of a memory living on, purging the shadow's history of a served memory and
    auditing `deleted` for a memory id still served."""
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1),
        _version("decision:k2", M2),
        _edge("decision:k2", M2, kept_by=RESTORED),
        *_residue("decision:k3", M3),
        *_residue("decision:k4", M4),
        *_residue("decision:k5", M5),
        *_residue("decision:k6", M6),
        *_residue("decision:k7", M7),
    )
    world.moved_here("decision:k1", M1, pinned=True)
    world.moved_here("decision:k2", M2)
    world.head("decision:k3", M3)
    world.head("decision:k4", M4, tombstoned_at=MOVED_AT, source_trace=SUPERSEDED_TRACE)
    world.moved_here("decision:k5", M5)
    world.here["decision:k5"] = _row("decision:k5", M9, namespace=NS)
    world.moved_here("decision:k6", M6)
    world.moved_here("decision:k7", M7, tombstoned_at=MOVED_AT)
    counts = await world.run()
    assert world.purged == [["decision:k3", "decision:k4", "decision:k5"]]
    taken_here = ["decision:k6", "decision:k7"]
    assert world.purged_both == [(taken_here, "retention", dict.fromkeys(taken_here, OLD + 1))]
    movers = ["decision:k1", "decision:k2", "decision:k4", "decision:k5", *taken_here]
    # One read of the names for the page's moves, then the audit's of the group taken there.
    assert world.here_reads == [movers, taken_here]
    # The authors of the rows in the shadow, then of those living on, whose read starts
    # in the shadow.
    assert world.author_reads == [["decision:k3"], ["decision:k1", "decision:k6"]]
    assert sorted(s["memory_id"] for s in world.audited) == [M3, M4, M5, M6, M7]
    assert counts["deleted"] == 5 and world.redacted == []
    assert set(world.here) == {"decision:k1", "decision:k2", "decision:k5"}
    # The rows that stay leave no key behind: the next turn waits for the forced interval.
    await world.run()
    assert world.pages == [""]


async def test_a_row_living_on_under_the_namespace_s_name_goes_once_its_pin_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row the cascade kept in the shadow beside its purge, pinned, was then stored
    under the namespace's name by a move, with its id; the key's edges all read `deleted`,
    so the cascade never judges it. Then the pin is removed. Fails when the next turn
    leaves the row: with nothing freezing it and its document removed for privacy, the
    cascade deletes such a row (R9)."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    world.moved_here("decision:k1", M1, pinned=True)
    await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    world.here["decision:k1"].pinned = False
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    counts = await world.run()
    assert world.purged_both == [(["decision:k1"], "retention", {"decision:k1": OLD + 1})]
    assert [(s["memory_id"], s["reason"]) for s in world.audited] == [
        (M1, "source_removed:retention")
    ]
    assert counts["deleted"] == 1 and world.here == {}


async def test_a_pinned_row_living_on_is_judged_by_its_author_before_the_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extractor wrote the decision in the shadow and a person pinned it there; the
    purge of the namespace's name kept it, and a move stored it under the namespace's
    name, whose first version there carries the pinner, the last writer before the move.
    The authors are read from the history on clickhouse-local. Fails when the author is
    read under the namespace's name first: the pinner reads as the row's editor, so the
    row stays after its pin is removed, where the cascade deletes a row nothing freezes
    (R9)."""
    moved: dict[str, Any] = {"actor": "user:pinner", "sha": KEPT}
    world = _Pass(
        monkeypatch,
        _version("decision:k1", M1, version=OLD - 2, actor=SYNC_WORKER_ACTOR, sha=KEPT),
        _version("decision:k1", M1, version=OLD - 1, **moved),  # the pin
        _version("decision:k1", M1, **moved),  # the move's tombstone
        _version("decision:k1", M1, namespace=NS, version=OLD + 1, **moved),
        _edge("decision:k1", M1),
    )
    monkeypatch.setattr(decision_lineage, "content_authors_of", CONTENT_AUTHORS_OF)
    world.moved_here("decision:k1", M1, pinned=True, content_sha256=KEPT, value="Decided pin.")
    await world.run()
    assert world.purged_both == [] and world.audited == [] and world.redacted == []
    world.here["decision:k1"].pinned = False
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    counts = await world.run()
    assert world.purged_both == [(["decision:k1"], "retention", {"decision:k1": OLD + 1})]
    assert counts["deleted"] == 1 and world.here == {}


async def test_a_row_living_on_kept_for_privacy_loses_the_extractor_s_text_under_both_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extractor wrote T1 in the shadow; a move stored the row under the namespace's
    name with T1, and a person then edited it to T2 there. The privacy removal's purge of
    the namespace's name alone left the move's tombstone, and the turn keeps the edited
    row. Fails when T1 stays in the history under the namespace's name, where the move
    carried it and a person's version wrote it, or in the shadow, or when T2 is
    redacted."""
    world = _Pass(
        monkeypatch,
        _version("decision:k1", M1, version=OLD - 1, actor=SYNC_WORKER_ACTOR, sha=MINED),
        _version("decision:k1", M1, actor="user:u-1", sha=MINED),  # the move's tombstone
        _version("decision:k1", M1, namespace=NS, version=OLD + 1, actor="user:u-1", sha=MINED),
        _version("decision:k1", M1, namespace=NS, version=OLD + 2, actor="user:u-1", sha=KEPT),
        _edge("decision:k1", M1, cause="optout"),
    )
    world.moved_here("decision:k1", M1, content_sha256=KEPT, value="Decided pin.", version=OLD + 2)
    world.authors["decision:k1"] = "user:u-1"
    counts = await world.run()
    assert world.purged == [] and world.purged_both == [] and world.audited == []
    assert world.redacted == [
        ((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 1, OLD]),
        ((NS, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD + 1]),
    ]
    assert counts["other_name_refused"] == 0
    await world.run()  # nothing left: the next turn waits for the forced interval
    assert world.pages == [""] and len(world.redacted) == 2


async def test_a_key_living_on_is_audited_once_neither_name_holds_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge of both names takes the row living on under the namespace's name and
    leaves the move's tombstone in the shadow (a busy fence there), and the next turn
    takes the tombstone. Fails when the first turn audits the key `deleted` while its
    tombstone stands in the shadow, which audits it twice."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    world.moved_here("decision:k1", M1)
    world.stuck = {"decision:k1"}
    await world.run()
    assert world.purged_both == [(["decision:k1"], "retention", {"decision:k1": OLD + 1})]
    assert world.audited == [] and world.here == {}
    world.stuck = set()
    counts = await world.run()
    assert world.purged == [["decision:k1"]]
    assert [(s["memory_id"], s["reason"]) for s in world.audited] == [
        (M1, "source_removed:retention")
    ]
    assert counts["deleted"] == 1


async def test_a_key_living_on_taken_under_an_erasure_cause_loses_its_edges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A speaker erasure's purge of the namespace's name alone kept the row, which a move
    then stored under the namespace's name, and nothing freezes it now. The turn takes it
    with the key's rows under both names through the real purge on clickhouse-local, over
    fakes of its deletes, its lineage link erase and its pages' focus. Fails when the key's
    `deleted` edges stay: an erasure that took both names leaves no edge of its keys."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    ch = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_sources"))
    await ch.execute(_version("decision:k1", M1))
    await ch.execute(_edge("decision:k1", M1, cause="erasure"))
    world = _Pass(monkeypatch)
    world.moved_here("decision:k1", M1)
    _purge_of_both_names(monkeypatch, world, ch)
    counts = await world.run()
    assert not any((await decision_sources.edges_of_decisions(ORG, [key])).values())
    assert [(s["memory_id"], s["reason"]) for s in world.audited] == [
        (M1, "source_removed:erasure")
    ]
    assert counts["deleted"] == 1 and world.here == {} and world.heads == {}


async def test_a_living_on_key_whose_shadow_side_is_left_loses_its_erasure_edges_next_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A speaker erasure's purge kept the row, which a move then stored under the
    namespace's name; the purge of both names takes that row and leaves the move's
    tombstone in the shadow (a busy fence there), and the next turn takes the tombstone
    under the shadow's name alone. The edges are on clickhouse-local. Fails when the key's
    `deleted` edges stay once both names are clean, as they would for good: an erasure
    that took both names leaves no edge of its keys."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    ch = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_sources"))
    await ch.execute(_version("decision:k1", M1))
    await ch.execute(_edge("decision:k1", M1, cause="erasure", kept_by="pinned"))
    world = _Pass(monkeypatch)
    world.local = ch  # type: ignore[assignment]
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    world.moved_here("decision:k1", M1)
    world.stuck = {"decision:k1"}
    await world.run()
    assert world.purged_both == [(["decision:k1"], "erasure", {"decision:k1": OLD + 1})]
    assert world.audited == [] and world.here == {}
    assert [e.state for e in (await decision_sources.edges_of_decisions(ORG, [key]))[key]] == [
        "deleted"
    ]
    world.stuck = set()
    counts = await world.run()
    assert world.purged == [["decision:k1"]]
    assert not any((await decision_sources.edges_of_decisions(ORG, [key])).values())
    assert [(s["memory_id"], s["reason"]) for s in world.audited] == [
        (M1, "source_removed:erasure")
    ]
    assert counts["deleted"] == 1


async def test_a_living_on_key_written_since_the_read_is_left_and_the_rest_of_its_group_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two rows living on under the namespace's name, nothing freezing either; a pin is
    written on one between the turn's read and its purge of both names, which raises
    HeadsMoved for it. Fails when the group stops there, the other key's rows left and the
    namespace's turn failed, or when the key written since is purged or audited in that
    turn rather than judged again at the next."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1), *_residue("decision:k2", M2))
    world.moved_here("decision:k1", M1)
    world.moved_here("decision:k2", M2)
    world.moved = {"decision:k2"}
    counts = await world.run()
    assert world.purged_both == [(["decision:k1"], "retention", {"decision:k1": OLD + 1})]
    assert [s["memory_id"] for s in world.audited] == [M1] and counts["deleted"] == 1
    assert set(world.here) == {"decision:k2"} and world.failures == []
    world.moved = set()
    await world.run()  # the key left reads its page again at the next turn
    assert world.pages == ["", ""]
    assert world.purged_both[1:] == [(["decision:k2"], "retention", {"decision:k2": OLD + 1})]
    assert [s["memory_id"] for s in world.audited] == [M1, M2]


async def test_rows_living_on_under_two_causes_are_purged_a_cause_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two rows living on under the namespace's name on one page, one whose purge recorded
    an erasure and one a retention. A purge of both names takes one cause, which its
    confirm writes and by which an erasure deletes the key's edges. Fails when both go in
    one group, purged under the first key's cause: the erasure's edges would then be
    written as a retention's and stay."""
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1, cause="retention"),
        *_residue("decision:k2", M2, cause="erasure"),
        *_residue("decision:k3", M3, cause="retention"),
    )
    for key, memory_id in (("decision:k1", M1), ("decision:k2", M2), ("decision:k3", M3)):
        world.moved_here(key, memory_id)
    await world.run()
    assert world.purged_both == [
        (["decision:k2"], "erasure", {"decision:k2": OLD + 1}),
        (
            ["decision:k1", "decision:k3"],
            "retention",
            dict.fromkeys(("decision:k1", "decision:k3"), OLD + 1),
        ),
    ]
    assert sorted(s["memory_id"] for s in world.audited) == [M1, M2, M3]


async def test_a_living_on_key_whose_head_in_the_shadow_moved_since_the_read_keeps_that_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row living on under the namespace's name, nothing freezing it; a labelled write
    stores a new head of the key in the shadow between the turn's read and its purge of
    both names. Fails when the purge takes that head, a write no one asked to delete: the
    purge of both names leaves it, the key unconfirmed and unaudited, only when it holds
    the shadow's head at the version the turn read (`held_there`)."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    world.moved_here("decision:k1", M1)
    purge = decision_purge.purge_keys

    async def written_there_first(org: str, keys: Any, **kw: Any) -> list[Any]:
        world.heads["decision:k1"].version = OLD + 5
        return await purge(org, keys, **kw)

    monkeypatch.setattr(decision_purge, "purge_keys", written_there_first)
    await world.run()
    assert world.purged_both == [(["decision:k1"], "retention", {"decision:k1": OLD + 1})]
    assert "decision:k1" in world.heads and world.heads["decision:k1"].version == OLD + 5
    assert world.audited == [] and world.failures == []


async def test_the_edges_an_erasure_s_keep_marked_are_read_in_key_order_within_bounds() -> None:
    """The keys every edge of which reads `deleted`, one written by an erasure's purge
    with a mark (`kept_by`), each with the memory id of its newest marked edge: what the
    residue pass deletes once no row of the key is left under either name, under the
    lease of the row that keep kept. Fails when a key with an edge standing, one whose
    erasure edge carries no mark (no keep of this build writes one), one marked under
    another cause, or a key of another namespace or org is read, when a key names the
    memory id of an older marked edge or of a newer unmarked one, or when the key order,
    the limit or either bound is not kept."""
    local = LocalCH(
        ddl("decision_sources"),
        _edge("decision:k1", M1, cause="erasure", kept_by="pinned"),
        _edge("decision:k1", M9, cause="erasure", kept_by="pinned", docs="chat", version=3),
        _edge("decision:k2", M2, cause="erasure"),
        _edge("decision:k3", M3, cause="erasure", kept_by="pinned"),
        _edge("decision:k3", M3, state="live", cause="", uri="b.md"),
        _edge("decision:k4", M4, kept_by="pinned"),
        _edge("decision:k5", M5, cause="erasure", kept_by=RESTORED),
        _edge("decision:k5", M6, docs="chat", version=5),
        _edge("decision:k6", M6, cause="erasure", kept_by="pinned").replace(f"'{NS}'", "'ops'"),
        _edge("decision:k7", M7, cause="erasure", kept_by="pinned").replace(f"'{ORG}'", "'x'"),
    )
    marks = decision_sources.erasure_marks
    assert await marks(ORG, NS, 10, ch=local) == {"decision:k1": M1, "decision:k5": M5}
    assert await marks(ORG, NS, 1, ch=local) == {"decision:k1": M1}
    assert await marks(ORG, NS, 10, after="decision:k1", ch=local) == {"decision:k5": M5}
    assert await marks(ORG, NS, 10, upto="decision:k4", ch=local) == {"decision:k1": M1}


async def test_the_marked_keys_share_the_page_s_bound_with_the_shadow_s_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keys whose edges an erasure's keep marked, with no row left under either name,
    beside residue keys in the shadow, two keys a page. A page ends where the first of its
    two reads that filled its bound ends. Fails when a turn deletes the edges of a marked
    key past the shadow's cut page, or purges a shadow key past a cut page of marked keys:
    the next turn starts after the page's bound. Fails too when a marked key is skipped."""
    monkeypatch.setattr(decision_residue, "PAGE_KEYS", 2)
    shadow = (("decision:k2", M2), ("decision:k3", M3), ("decision:k7", M7))
    marked = (("decision:k1", M1), ("decision:k5", M5), ("decision:k6", M6), ("decision:k8", M9))
    world = _Pass(
        monkeypatch,
        *(st for key, memory_id in shadow for st in _residue(key, memory_id)),
        *(_edge(key, memory_id, cause="erasure", kept_by="pinned") for key, memory_id in marked),
    )
    for key, memory_id in shadow:
        world.head(key, memory_id)
    erased = _erase_recorded(monkeypatch, world)
    await world.run()  # the shadow's page cut at k3
    assert erased == [["decision:k1"]] and world.purged == [["decision:k2", "decision:k3"]]
    await world.run()  # the marked keys' page cut at k6, before k7
    assert erased[1:] == [["decision:k5", "decision:k6"]] and len(world.purged) == 1
    await world.run()
    assert erased[2:] == [["decision:k8"]] and world.purged[1:] == [["decision:k7"]]
    assert world.pages == ["", "decision:k3", "decision:k6"]


async def test_an_erasure_s_edges_whose_delete_failed_beside_a_clean_shadow_go_next_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A speaker erasure kept the row in the shadow for a pin, since removed: the turn
    takes the row there, and the delete of the key's edges then fails. Another key's
    edges carry the same mark with no row in the shadow and a row under the namespace's
    name. The edges and the history are on clickhouse-local. Fails when the first key's
    edges stay once the shadow no longer names it, as they would for good; when its
    lineage links are not erased under its row's memory id before its edges at each try;
    when its row's deletion goes unaudited or is audited again; or when a key whose row
    the namespace's name holds loses its edges."""
    k1 = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    k2 = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k2")
    ch = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_sources"))
    await ch.execute(_version("decision:k1", M1))
    await ch.execute(_edge("decision:k1", M1, cause="erasure", kept_by="pinned"))
    await ch.execute(_edge("decision:k2", M2, cause="erasure", kept_by="pinned"))
    world = _Pass(monkeypatch)
    world.local = ch  # type: ignore[assignment]
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    world.head("decision:k1", M1)
    world.here["decision:k2"] = _row("decision:k2", M2, namespace=NS)
    calls = _delete_fails_once(monkeypatch, "delete_at_read")
    await world.run()
    assert world.purged == [["decision:k1"]] and world.failures == ["residue"]
    assert [s["memory_id"] for s in world.audited] == [M1]
    assert await _edge_states(k1) == ["deleted"]
    await world.run()
    assert world.pages == ["", ""] and world.purged == [["decision:k1"]]
    assert calls == [["decision:k1"], ["decision:k1"]]
    assert world.linked == [(["decision:k1"], {"decision:k1": M1})] * 2
    assert await _edge_states(k1) == [] and await _edge_states(k2) == ["deleted"]
    assert [s["memory_id"] for s in world.audited] == [M1] and world.failures == ["residue"]


async def test_a_living_on_erasure_whose_confirm_failed_once_both_names_were_clean_loses_its_edges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A speaker erasure kept the row for a pin, since removed, and a move stored it under
    the namespace's name. The turn takes it with the key's rows under both names through
    the real purge on clickhouse-local, whose confirm then fails to delete the key's
    edges. Fails when the edges stay once neither name holds a row of the key, as they
    would for good, or when the row's deletion goes unaudited or is audited again."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    ch = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_sources"))
    await ch.execute(_version("decision:k1", M1))
    await ch.execute(_edge("decision:k1", M1, cause="erasure", kept_by="pinned"))
    world = _Pass(monkeypatch)
    world.moved_here("decision:k1", M1)
    _purge_of_both_names(monkeypatch, world, ch)
    _delete_fails_once(monkeypatch, "_delete_keys")
    await world.run()
    assert world.failures == ["residue"] and world.here == {} and world.heads == {}
    assert [s["memory_id"] for s in world.audited] == [M1]
    assert await _edge_states(key) == ["deleted"]
    await world.run()
    assert world.pages == ["", ""] and await _edge_states(key) == []
    assert [s["memory_id"] for s in world.audited] == [M1] and world.failures == ["residue"]


@pytest.mark.parametrize("living_on", [False, True], ids=["in the shadow", "living on"])
async def test_an_erasure_recorded_beside_another_cause_loses_its_edges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, living_on: bool
) -> None:
    """The key's purges recorded an erasure, which kept its row for a pin since removed,
    beside a change of channel in another document namespace, which sorts first and is the
    cause the turn takes the row under: in the shadow, or living on under the namespace's
    name. The edges are on clickhouse-local. Fails when the key's edges stay once its rows
    are gone from both names, as they do where the cause the pass took the row under alone
    decides: an erasure that took both names leaves no edge of its keys."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    ch = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_sources"))
    await ch.execute(_version("decision:k1", M1))
    await ch.execute(_edge("decision:k1", M1, cause="channel_change", docs="chat"))
    await ch.execute(_edge("decision:k1", M1, cause="erasure", kept_by="pinned"))
    [found] = await decision_sources.shadow_keys(ORG, NS, 10, ch=ch)
    assert decision_residue.residue_cause(found, OLD + 1) == decision_residue.Residue(
        "channel_change", restored=False, erased=True
    )
    world = _Pass(monkeypatch)
    world.local = ch  # type: ignore[assignment]
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    if living_on:
        world.moved_here("decision:k1", M1)
    else:
        world.head("decision:k1", M1)
    await world.run()
    if living_on:
        assert world.purged_both == [(["decision:k1"], "channel_change", {"decision:k1": OLD + 1})]
    else:
        assert world.purged == [["decision:k1"]]
    assert await _edge_states(key) == []
    assert [s["reason"] for s in world.audited] == ["source_removed:channel_change"]


async def test_a_marked_key_whose_row_stands_in_the_shadow_with_no_history_keeps_its_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker erasure kept a pinned row in the shadow and marked the key's edges; the
    memory retention window then removed the row's history while the row, kept by its own
    expiry, stands (as it reads on a replica that holds the row and not its history yet).
    Another marked key holds no row under either name. Fails when the first key's edges
    go: once its pin is removed nothing would judge its row again, since a key is residue
    only by its `deleted` edges."""
    world = _Pass(
        monkeypatch,
        _edge("decision:k1", M1, cause="erasure", kept_by="pinned"),
        _edge("decision:k2", M2, cause="erasure", kept_by="pinned"),
    )
    world.head("decision:k1", M1, pinned=True)
    erased = _erase_recorded(monkeypatch, world)
    await world.run()
    assert erased == [["decision:k2"]] and world.purged == [] and world.audited == []
    assert world.linked == [(["decision:k2"], {"decision:k2": M2})]
    assert world.here_reads == [["decision:k1", "decision:k2"]]
    assert await _edge_states((NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")) == ["deleted"]


async def test_a_marked_key_waits_while_the_mutation_tables_are_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page that holds a key whose edges an erasure's keep marked, with no row under
    either name, and no residue key, while the mutation tables are behind. Fails when the
    turn deletes the key's links or edges then, or leaves the page without a later turn
    reading it again."""
    world = _Pass(monkeypatch, _edge("decision:k1", M1, cause="erasure", kept_by="pinned"))
    erased = _erase_recorded(monkeypatch, world)
    world.behind = True
    await world.run()
    assert erased == [] and world.linked == [] and world.here_reads == []
    world.behind = False
    await world.run()
    assert world.pages == ["", ""] and erased == [["decision:k1"]]
    assert world.linked == [(["decision:k1"], {"decision:k1": M1})]


async def test_the_erase_of_an_erasure_s_edges_takes_only_the_deleted_edges_it_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two keys an erasure's keep marked, on clickhouse-local: one beside a live edge
    another incarnation wrote at the key since, and, between the erase's read of the
    edges and its delete, a live edge written at the first key and a `deleted` edge of
    the second rewritten by another purge. Fails when an edge that is not `deleted`, or a
    version written since the read, goes (each is another writer's, and Loom deletes only
    what its writer asked), when a `deleted` edge read is left, or when a key is answered
    with an edge it read left."""
    k1 = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    k2 = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k2")
    ch = KeptCH(tmp_path, ddl("decision_sources"))
    await ch.execute(_edge("decision:k1", M1, cause="erasure", kept_by="pinned"))
    await ch.execute(_edge("decision:k1", M2, state="live", cause="", uri="a.md"))
    await ch.execute(_edge("decision:k2", M3, cause="erasure", kept_by="pinned"))
    await ch.execute(_edge("decision:k2", M3, cause="erasure", kept_by="pinned", docs="chat"))
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    read = decision_sources.edges_of_decisions

    async def read_then_written(org: str, keys: Any, **kw: Any) -> Any:
        found = await read(org, keys, **kw)
        await ch.execute(_edge("decision:k1", M2, state="live", cause="", uri="b.md", version=9))
        await ch.execute(_edge("decision:k2", M4, cause="retention", docs="chat", version=9))
        return found

    monkeypatch.setattr(decision_sources, "edges_of_decisions", read_then_written)
    assert await decision_purge.erase_edges(ORG, [k1, k2]) == [k1, k2]
    stored = await read(ORG, [k1, k2])
    assert sorted((e.source_uri, e.state) for e in stored[k1]) == [
        ("a.md", "live"),
        ("b.md", "live"),
    ]
    assert [(e.doc_namespace, e.cause, e.memory_id) for e in stored[k2]] == [
        ("chat", "retention", M4)
    ]


async def test_an_erasure_s_edge_left_after_its_delete_keeps_its_key_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two keys an erasure's keep marked, on clickhouse-local, whose `deleted` edges one
    DELETE takes, the first key's edge still there after it at a version at or below the
    one read (as a replica that has not applied the delete reads it). Fails when that key
    is answered done while its edge is left: the turn would not be marked behind, and the
    edge would wait for its page's next reading rather than the next turn."""
    k1 = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    k2 = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k2")
    ch = KeptCH(tmp_path, ddl("decision_sources"))
    await ch.execute(_edge("decision:k1", M1, cause="erasure", kept_by="pinned"))
    await ch.execute(_edge("decision:k2", M2, cause="erasure", kept_by="pinned"))
    real = ch.execute

    async def execute(sql: str, *args: Any, **kw: Any) -> int:
        written = await real(sql, *args, **kw)
        if sql.lstrip().startswith("DELETE"):
            # an older version of the edge the delete did not take
            await real(_edge("decision:k1", M1, cause="erasure", kept_by="pinned", version=3))
        return written

    monkeypatch.setattr(ch, "execute", execute)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    assert await decision_purge.erase_edges(ORG, [k1, k2]) == [k2]
    assert await _edge_states(k1) == ["deleted"] and await _edge_states(k2) == []


async def test_a_living_on_erasure_whose_link_erase_failed_loses_its_links_and_edges_next_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A speaker erasure kept the row for a pin, since removed, and a move stored it under
    the namespace's name. The turn takes it with the key's rows under both names through
    the real purge on clickhouse-local, whose erase of the key's lineage links then fails
    (a busy lease), so its confirm leaves the key. Fails when the links and the edges stay
    once neither name holds a row of the key, as they would for good, when the links are
    not erased under the kept row's memory id, or when the row's deletion goes unaudited
    or is audited again."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    ch = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_sources"))
    await ch.execute(_version("decision:k1", M1))
    await ch.execute(_edge("decision:k1", M1, cause="erasure", kept_by="pinned"))
    world = _Pass(monkeypatch)
    world.moved_here("decision:k1", M1)
    _purge_of_both_names(monkeypatch, world, ch)
    world.links_left = {"decision:k1"}
    await world.run()
    assert world.here == {} and world.heads == {} and world.failures == []
    assert [keys for keys, _ids in world.linked] == [["decision:k1"]]
    assert [s["memory_id"] for s in world.audited] == [M1]
    assert await _edge_states(key) == ["deleted"]
    world.links_left = set()
    await world.run()
    assert world.pages == ["", ""] and await _edge_states(key) == []
    assert world.linked[1:] == [(["decision:k1"], {"decision:k1": M1})]
    assert [s["memory_id"] for s in world.audited] == [M1]


async def test_of_the_keys_a_move_wrote_deleted_the_pass_judges_only_those_a_mark_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five keys a decision move wrote `deleted`, each with its row left in the source's
    shadow. A move of an earlier build left k1's served row there unjudged and deleted the
    `kept` edge that may have recorded a person's restore, so nothing on the row or its
    edges says why it stays. A move of this build kept k2's and k3's rows for a restore
    and k4's and k5's for a pin, and marked their edges so; the person has since deleted
    k2's row and removed k4's pin, and k3's and k5's are as they were. Fails when the pass
    takes k1's row, which a restore no longer recorded may keep, when it leaves k2's
    tombstone or k4's row, whose history keeps the decision's text in the source's shadow
    once its edges read `deleted`, out of reach of a later erasure of the decision at the
    target, when it takes k3's or k5's served row, or when it reads an author for a key
    whose restore is marked."""
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1, cause=MOVED_CAUSE),
        *(
            statement
            for key, memory_id, mark in (
                ("decision:k2", M2, RESTORED),
                ("decision:k3", M3, RESTORED),
                ("decision:k4", M4, "pinned"),
                ("decision:k5", M5, "pinned"),
            )
            for statement in (
                _version(key, memory_id),
                _edge(key, memory_id, cause=MOVED_CAUSE, kept_by=mark),
            )
        ),
    )
    world.head("decision:k1", M1)
    deleted = world.head("decision:k2", M2, tombstoned_at=datetime(2026, 1, 1, tzinfo=UTC))
    world.head("decision:k3", M3)
    unpinned = world.head("decision:k4", M4)
    world.head("decision:k5", M5, pinned=True)
    counts = await world.run()
    assert world.purged == [["decision:k2", "decision:k4"]]
    assert world.author_reads == [["decision:k4", "decision:k5"]]
    assert world.redacted == []  # a move's cause is no privacy cause
    assert [s["memory_id"] for s in world.audited] == [deleted.memory_id, unpinned.memory_id]
    assert {s["reason"] for s in world.audited} == {f"source_removed:{MOVED_CAUSE}"}
    assert counts["deleted"] == 2
    assert {"decision:k1", "decision:k3", "decision:k5"} <= world.heads.keys()


async def test_each_head_the_purge_took_is_audited_under_its_row_s_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A residue row carries the labels of the shadow it lives in. Fails when the audit
    subject of its purge carries no label (served to every reader of the namespace, who
    may not read the row) or names a document (a `deleted` edge keeps no address)."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    row = world.head("decision:k1", M1, label_set_id=7, reach_removed=["r#0:set"])
    await world.run()
    [subject] = world.audited
    assert subject[audit_label.FIELD] == [audit_label.label_of(row)]
    assert subject[audit_label.FIELD][0]["namespace"] == SHADOW
    assert not {"doc_namespace", "address_sha256"} & set(subject)


async def test_a_key_written_since_the_read_is_left_and_the_rest_of_its_group_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge goes over the head version the pass judged (`held_at`). Fails when a head
    written since (a pin, an edit) stops the keys beside it in its group, when the key
    written since is purged or audited, or when the leg does not come back to it at the
    next pass."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1), *_residue("decision:k2", M2))
    world.head("decision:k1", M1)
    world.head("decision:k2", M2)
    world.moved = {"decision:k1"}
    counts = await world.run()
    assert world.purged == [["decision:k2"]]
    assert [s["memory_id"] for s in world.audited] == [M2]
    assert counts["deleted"] == 1
    world.moved = set()
    await world.run()  # behind: no clock moved
    assert world.pages == ["", ""] and world.purged[-1] == ["decision:k1"]


async def test_a_purge_waits_while_the_mutation_tables_are_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the leg purges while the mutation tables hold two unfinished mutations,
    as the cascade's own purge never does, or when it does not read the same page again
    at the next pass."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    world.head("decision:k1", M1)
    world.behind = True
    await world.run()
    assert world.purged == [] and world.audited == []
    world.behind = False
    await world.run()
    assert world.pages == ["", ""] and world.purged == [["decision:k1"]]


async def test_the_leg_reads_a_page_a_turn_and_takes_no_shadow_s_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a page cut at its bound does not continue from its last key at the next
    pass or does not mark the pass behind (`page_cut`, so the walk goes on at the
    worker's behind interval), when a read that finished reads again before the forced
    interval, when a shadow's own name (a discovery may list it) reads a page, or when the
    leg runs with the cascade off."""
    monkeypatch.setattr(decision_residue, "PAGE_KEYS", 2)
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1),
        *_residue("decision:k2", M2),
        *_residue("decision:k3", M3),
    )
    cut = await world.run()
    last = await world.run()
    await world.run()  # the last page was not cut: the read finished
    assert (cut["page_cut"], last["page_cut"]) == (1, 0)
    assert world.pages == ["", "decision:k2"]
    assert world.purged == [["decision:k1", "decision:k2"], ["decision:k3"]]
    await world.run(SHADOW)
    assert world.pages == ["", "decision:k2"]
    monkeypatch.setattr(settings, "decision_cascade_enabled", False)
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    await world.run()
    assert world.pages == ["", "decision:k2"]


async def test_a_head_at_another_version_than_the_page_read_is_held_for_the_next_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The head read after the page stands at a version the history did not hold (an
    extractor re-mine before its edge lands, or under the Postgres authority a version not
    yet published to ClickHouse). The turn holds the key, counted, and the walk moves on.
    Fails when the pass judges and purges that head over its own version (`held_at` would
    let the purge through), when the key holds the walk, its page read again at each turn,
    or when the next walk does not come back to the key."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    world.head("decision:k1", M1, version=OLD + 5)
    counts = await world.run()
    assert world.purged == [] and world.audited == [] and world.author_reads == []
    assert counts["residue_waiting"] == 1
    world.heads["decision:k1"].version = OLD
    await world.run()  # no walk owed: no clock moved
    assert world.pages == [""]
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    await world.run()
    assert world.pages == ["", ""] and world.purged == [["decision:k1"]]
    assert world.held == [{"decision:k1": OLD}]


async def test_under_a_provider_s_terms_the_rows_derived_from_the_decision_go_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider's terms took the decision, whose row in the shadow a row of another
    writer was derived from. Fails when the pass purges the decision before the rows
    derived from it are confirmed gone (once its head is gone, the derived purge answers
    without reading any edge, and the derived row keeps the text the terms ended), when
    the derived purge does not judge the row in the shadow, when a key under another cause
    waits for it, or when the derived rows' audit subjects are not written."""
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1, cause="rolling_expired"),
        *_residue("decision:k2", M2),
    )
    world.head("decision:k1", M1)
    world.head("decision:k2", M2)
    world.derived_rows = world.derived_left = {"decision:k1"}
    await world.run()
    assert world.derived == [(["decision:k1"], "rolling_expired", ["decision:k1"], {"decision:k1"})]
    assert world.purged == [["decision:k2"]]
    assert [s["memory_id"] for s in world.audited] == [M2]
    world.derived_left = set()
    await world.run()  # behind: no clock moved
    assert world.pages == ["", ""] and world.purged[-1] == ["decision:k1"]
    assert [(s["reason"], s.get("of", s.get("memory_id"))) for s in world.audited[1:]] == [
        ("derived_from:rolling_expired", "decision:k1"),
        ("source_removed:rolling_expired", M1),
    ]


MINED, WRITTEN = ("b" * 64, "c" * 64)
# the pinned row's text, and that text as the extractor stated it while the decision was
# proposed
KEPT, PROPOSED = sha256_value("Decided pin."), sha256_value("Proposed pin.")


async def test_a_row_kept_under_a_privacy_cause_loses_the_texts_the_extractor_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person pinned the decision's row in the shadow, and the purge of the namespace's
    name took the whole decision under a privacy cause. The row stays, as the cascade keeps
    it, and its history loses what the extractor wrote there, as the cascade's keep
    redacts it. Fails when a version stating a text the extractor wrote stays served by
    the shadow's history, when the row's own text, as decided or as proposed, or a text a
    person wrote is redacted, or when the leg stays behind once the redaction landed."""
    world = _Pass(
        monkeypatch,
        _version("decision:k1", M1, version=OLD - 3, actor=SYNC_WORKER_ACTOR, sha=PROPOSED),
        _version("decision:k1", M1, version=OLD - 2, actor=SYNC_WORKER_ACTOR, sha=MINED),
        _version("decision:k1", M1, version=OLD - 1, actor="user:u-1", sha=WRITTEN),
        _version("decision:k1", M1, actor=SYNC_WORKER_ACTOR, sha=KEPT),
        _edge("decision:k1", M1, cause="optout"),
    )
    world.head("decision:k1", M1, pinned=True, content_sha256=KEPT, value="Decided pin.")
    counts = await world.run()
    assert world.purged == [] and world.audited == []
    assert world.redacted == [((SHADOW, EXTRACTOR_AGENT, "-", "-", "decision:k1"), [OLD - 2])]
    assert counts["other_name_refused"] == 0
    await world.run()  # nothing left there: the next turn waits for the forced interval
    assert world.pages == [""] and len(world.redacted) == 1


async def test_a_head_the_purge_leaves_is_neither_audited_nor_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge ran and left the key's head there (a busy fence deletes nothing), and
    confirms no key. Fails when the key is audited `deleted` or counted while its row is
    still served, or when the next pass does not read the page again."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    world.head("decision:k1", M1)
    world.stuck = {"decision:k1"}
    counts = await world.run()
    assert world.purged == [["decision:k1"]]
    assert world.audited == [] and counts["deleted"] == 0
    world.stuck = set()
    counts = await world.run()  # behind: no clock moved
    assert world.pages == ["", ""] and world.purged[-1] == ["decision:k1"]
    assert [s["memory_id"] for s in world.audited] == [M1] and counts["deleted"] == 1


async def test_a_purge_that_fails_audits_what_it_took_and_the_leg_keeps_its_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The purge of the second page's group took the key's rows, then raised. Fails when
    the head it took goes unaudited (no later pass finds more than its history, whose turn
    audits nothing), when the failure is not noted, or when the next pass does not read the
    failed turn's page again from its cursor."""
    monkeypatch.setattr(decision_residue, "PAGE_KEYS", 2)
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1),
        *_residue("decision:k2", M2),
        *_residue("decision:k3", M3),
    )
    world.head("decision:k3", M3)
    world.raising = {"decision:k3"}
    await world.run()
    counts = await world.run()
    assert world.purged == [["decision:k1", "decision:k2"], ["decision:k3"]]
    assert [s["memory_id"] for s in world.audited] == [M3] and counts["deleted"] == 1
    assert world.failures == ["residue"]
    world.raising = set()
    await world.run()
    assert world.pages == ["", "decision:k2", "decision:k2"] and len(world.purged) == 2


async def test_a_stop_before_a_group_purges_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The supervisor asked the pass to stop while the turn judged its page. Fails when a
    group is purged after the stop, or when the stop is caught as a failure of the leg."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    world.head("decision:k1", M1)
    world.stop_at_authors = True
    with pytest.raises(pass_context.PassStopped):
        await world.run()
    assert world.purged == [] and world.audited == [] and world.failures == []


def _edge_of(key: Any, *, restored: bool) -> LineageEdge:
    """The edge of `key`'s row M1 from a.md: `kept`, a restore in `kept_by`, as the cascade
    writes a person's restore, or `live`."""
    return LineageEdge(
        org=ORG,
        key=key,
        doc_namespace="docs",
        source_uri="a.md",
        memory_id=M1,
        section="",
        doc_revision=1,
        origin="meeting",
        item_type="meeting_notes",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="kept" if restored else "live",
        cause="retention",
        kept_by=RESTORED if restored else "",
        pass_id="",
        doc_user_id="u",
        version=4,
    )


async def _kept_world(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, edge: LineageEdge
) -> tuple[KeptCH, list[Any]]:
    """The key's edge and its memory version on clickhouse-local, and the real purge of
    the namespace's name alone over fakes of its deletes, its lineage link erase and its
    pages' focus; answers the client and the purges of the key's other name."""
    ch = KeptCH(tmp_path, ddl("memory_versions"), ddl("decision_sources"))
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    await ch.insert(decision_sources.TABLE, [decision_sources._row(edge, edge.version)])
    await ch.execute(_version(edge.key[4], edge.memory_id))
    there: list[Any] = []

    async def stated_elsewhere(org: str, key: Any) -> decision_purge.Stated:
        # A text the row's history there does not hold, and no memory version under NS.
        return decision_purge.Stated([frozenset({"ab" * 32})], [1])

    async def purge_group(org: str, ns: str, identity: Any, group: Any, **kw: Any) -> list[str]:
        return list(group)

    async def erase_purged(org: str, ns: str, keys: Any, *args: Any, **kw: Any) -> list[str]:
        return list(keys)

    async def nothing(*args: Any, **kw: Any) -> None:
        return None

    async def under_other_name(org: str, keys: Any, **kw: Any) -> list[Any]:
        there.append(keys)
        return list(keys)

    monkeypatch.setattr(decision_purge, "stated_by_key", stated_elsewhere)
    monkeypatch.setattr(decision_purge, "_purge_group", purge_group)
    monkeypatch.setattr(decision_purge.decision_lineage_links, "erase_purged", erase_purged)
    monkeypatch.setattr(decision_purge, "_focus_resting", nothing)
    monkeypatch.setattr(decision_purge, "_purge_other_name", under_other_name)
    return ch, there


async def _residue_turn(monkeypatch: pytest.MonkeyPatch, ch: KeptCH) -> _Pass:
    """The lineage worker's residue turn over `ch`, the key's row in the shadow served,
    pinned no longer."""
    world = _Pass(monkeypatch)
    world.local = ch  # type: ignore[assignment]
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    world.head("decision:k1", M1)
    await world.run()
    assert world.pages == [""]
    return world


@pytest.mark.parametrize(
    ("cause", "restored", "pinned"),
    [
        ("retention", True, False),
        ("retention", False, True),
        ("retention", True, True),
        ("erasure", False, True),
        ("erasure", True, True),
    ],
    ids=[
        "restored",
        "pinned then unpinned",
        "restored, then pinned, then unpinned",
        "erasure, pinned then unpinned",
        "erasure, restored, then pinned, then unpinned",
    ],
)
async def test_a_row_the_cascade_kept_beside_its_purge_is_judged_at_the_residue_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cause: str, restored: bool, pinned: bool
) -> None:
    """The decision is served under both names of its key (a supersede that failed), and a
    privacy removal, an erasure's too, deletes it while a person stands behind its row in
    the shadow: a restore the cascade wrote on its edge, a pin, or a restore and then a
    pin, which `lineage.frozen_reason` names first. The cascade keeps that row and purges
    the namespace's name alone (`act_deletes`), whose confirm writes every edge of the key
    `deleted`, on clickhouse-local, why the row stays in `kept_by`, a restore whatever
    reason came first. Then the lineage worker's residue turn reads the shadow, where the
    row is pinned no longer. Fails when that turn purges a restored row, whose restore
    lived on the edge the purge wrote `deleted` and which the row itself cannot show, or
    leaves the row whose pin was removed and that no one restored: with nothing freezing
    it and its document removed for privacy, the cascade deletes such a row (R9). Fails
    too when an erasure's confirm deletes the key's edges, as it does for a key whose rows
    the purge took under both names: no `deleted` edge then tells the pass that the row
    there is residue; and when the turn that takes an erasure's row leaves the key's
    edges, where an erasure that took both names leaves none."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    edge = _edge_of(key, restored=restored)
    ch, there = await _kept_world(monkeypatch, tmp_path, edge)
    batch = decision_cascade_acts.Batch(
        org=ORG,
        namespace=NS,
        pass_id="p1",
        heads={"decision:k1": _row("decision:k1", M1, namespace=NS)},
        edges={"decision:k1": [edge]},
        live=lambda _ref: False,
        causes={("decision:k1", "docs", "a.md"): (cause, None)},
        counts=Counter(),
        beside={"decision:k1": _row("decision:k1", M1, pinned=pinned)},
        beside_authors={"decision:k1": SYNC_WORKER_ACTOR},
    )
    now = datetime.fromtimestamp(OLD / 10**9 + 86400, UTC)
    ready = [("decision:k1", decision_cascade_acts.Verdict("delete", cause))]
    assert await decision_cascade_acts.act_deletes(batch, ready, now) == []
    assert there == [] and batch.counts["deleted"] == 1
    [found] = await decision_sources.shadow_keys(ORG, NS, 10)
    mark = RESTORED if restored else "pinned"
    assert (found.standing_edges, found.purges) == (0, ((M1, cause, mark),))

    world = await _residue_turn(monkeypatch, ch)
    if restored:
        assert world.purged == [] and world.audited == []
    else:
        assert world.purged == [["decision:k1"]]
        assert [s["reason"] for s in world.audited] == [f"source_removed:{cause}"]
    # Once the pass takes the row under an erasure cause, no edge of the key is left.
    stored = await decision_sources.edges_of_decisions(ORG, [key])
    gone = cause == "erasure" and not restored
    assert [e.state for e in stored.get(key, [])] == ([] if gone else ["deleted"])


def test_the_row_beside_a_key_reads_a_persons_restore_whichever_edge_comes_first() -> None:
    """A person restored the decision's row in the shadow, beside its key's head, while one
    of its documents was gone: its edge kept for the restore comes after one kept for a
    version a person attested. Fails when the cascade reads the first `kept` edge alone:
    the row shows no reason, so a privacy removal's delete takes the row a person
    restored, and a purge that keeps it writes no restore to the key's `deleted` edges."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    restored = _edge_of(key, restored=True)
    attested = replace(restored, source_uri="b.md", kept_by="attested")
    batch = decision_cascade_acts.Batch(
        org=ORG,
        namespace=NS,
        pass_id="p1",
        heads={"decision:k1": _row("decision:k1", M1, namespace=NS)},
        edges={"decision:k1": [attested, restored]},
        live=lambda _ref: False,
        causes={},
        counts=Counter(),
        beside={"decision:k1": _row("decision:k1", M1)},
        beside_authors={"decision:k1": SYNC_WORKER_ACTOR},
    )
    kept = decision_cascade_acts._kept_beside_by(batch, "decision:k1", "retention")
    assert kept == RESTORED
    assert decision_cascade_acts._restored_beside(batch, "decision:k1", kept)


async def test_an_expiry_that_keeps_a_restored_then_pinned_row_there_writes_the_restore(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A person restored the decision's row in the shadow, which the cascade recorded on
    the row's edge, then pinned it. A privacy removal's late rows leave the decision no
    version, so the expiry purges it whole (`decision_rederive._expire_key`) through the
    real purge on clickhouse-local, which keeps that row and takes the namespace's name
    alone. Then the pin is removed. Fails when the purge writes no restore to the key's
    `deleted` edges because the pin comes first, and the residue turn then purges the row
    a person restored."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    ch, there = await _kept_world(monkeypatch, tmp_path, _edge_of(key, restored=True))
    late = [
        Rederivation(
            key=key,
            record_id="v1",
            removal_id="rm-1",
            cause="retention",
            due_at=datetime.fromtimestamp(OLD / 10**9, UTC),
            sources=(("docs", "a.md"),),
            state=PENDING,
            released=True,
            version=1,
        )
    ]
    unmoved = [late, []]  # pending as read, then gone with the purge
    ended: list[Any] = []

    @asynccontextmanager
    async def lease(*args: Any, **kw: Any) -> AsyncIterator[None]:
        yield None

    async def heads_there(idents: Any) -> dict[Any, Any]:
        return {i: _row("decision:k1", M1, pinned=True) for i in idents}

    async def authors(org: str, ns: str, rows: Any) -> dict[str, str]:
        return {r.memory_key: SYNC_WORKER_ACTOR for r in rows}

    async def head(org: str, key: Any) -> SimpleNamespace:
        return _row("decision:k1", M1, namespace=NS)

    async def versions(org: str, ns: str, keys: Any, **kw: Any) -> dict[Any, Any]:
        return {}

    async def pending(org: str, key: Any, rows: Any) -> list[Any]:
        return unmoved.pop(0)

    async def purged(org: str, key: Any, rows: Any, **kw: Any) -> int:
        ended.extend(rows)
        return len(rows)

    monkeypatch.setattr(decision_rederive, "_head", head)
    monkeypatch.setattr(decision_rederive, "review_lease", lease)
    monkeypatch.setattr(decision_rederive, "_unmoved", pending)
    monkeypatch.setattr(decision_rederive, "_purged", purged)
    monkeypatch.setattr(decision_versions_read, "versions", versions)
    monkeypatch.setattr(
        decision_rederive, "expiry_plan", lambda *_a, **_k: SimpleNamespace(current=None)
    )
    monkeypatch.setattr(decision_purge, "heads_under_other_name", heads_there)
    monkeypatch.setattr(decision_lineage, "content_authors_of", authors)
    assert await decision_rederive._expire_key(ORG, key, late) == 1
    assert there == [] and ended == late
    [found] = await decision_sources.shadow_keys(ORG, NS, 10)
    assert (found.standing_edges, found.purges) == (0, ((M1, "retention", RESTORED),))

    world = await _residue_turn(monkeypatch, ch)
    assert world.purged == [] and world.audited == []


async def test_a_row_a_move_kept_for_a_pin_goes_at_the_residue_turn_once_the_pin_is_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A decision move purges its source under both names of the key
    (`decision_moves._purge`) through the real purge on clickhouse-local while a person
    pins the decision's row in the source's shadow: the move keeps that row, takes the
    source's name alone and writes every edge of the key `deleted`, cause `moved`, the pin
    in `kept_by`. Then the person removes the pin. A privacy removal of the decision works
    on its key at the target and never reaches the source's shadow, so the lineage
    worker's residue turn is what takes the row once nothing freezes it. Fails when the
    move's confirm writes no mark, or the turn leaves a key a move wrote `deleted` and
    marked for a pin: the row, with the decision's text, would stay in the source's shadow
    for good."""
    key = (NS, EXTRACTOR_AGENT, "-", "-", "decision:k1")
    ch, there = await _kept_world(monkeypatch, tmp_path, _edge_of(key, restored=False))

    async def pinned_there(idents: Any) -> dict[Any, Any]:
        return {i: _row("decision:k1", M1, pinned=True) for i in idents}

    async def authors(org: str, ns: str, rows: Any) -> dict[str, str]:
        return {r.memory_key: SYNC_WORKER_ACTOR for r in rows}

    monkeypatch.setattr(decision_purge, "rows_under_other_name", pinned_there)
    monkeypatch.setattr(decision_moves, "content_authors_of", authors)
    done = await decision_moves._purge(
        ORG, NS, ["decision:k1"], until=time.monotonic() + 5, moved_to="docs", both_names=True
    )
    assert done == ({"decision:k1"}, set()) and there == []
    [found] = await decision_sources.shadow_keys(ORG, NS, 10)
    assert (found.standing_edges, found.purges) == (0, ((M1, MOVED_CAUSE, "pinned"),))

    world = await _residue_turn(monkeypatch, ch)
    assert world.purged == [["decision:k1"]]
    assert [s["reason"] for s in world.audited] == [f"source_removed:{MOVED_CAUSE}"]


async def test_a_row_the_residue_turn_kept_goes_once_its_pin_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person pinned the residue row, and the turn kept it; later the person removed the
    pin. Fails when the next turn leaves the row: with nothing freezing it and its document
    removed for privacy, the cascade deletes such a row (R9), as the turn that kept it
    judged it from the row alone."""
    world = _Pass(monkeypatch, *_residue("decision:k1", M1))
    world.head("decision:k1", M1, pinned=True)
    await world.run()
    assert world.purged == [] and world.audited == []
    world.head("decision:k1", M1)
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    counts = await world.run()
    assert world.purged == [["decision:k1"]] and counts["deleted"] == 1
    assert [s["reason"] for s in world.audited] == ["source_removed:retention"]


async def test_a_key_left_on_the_last_page_reads_that_page_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shadow of three keys read two a page, whose last page leaves its key (a busy fence
    leaves the head). Fails when the next turn starts the walk again from the first key,
    which reads every page before it again, rather than that page."""
    monkeypatch.setattr(decision_residue, "PAGE_KEYS", 2)
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1),
        *_residue("decision:k2", M2),
        *_residue("decision:k3", M3),
    )
    world.head("decision:k3", M3)
    world.stuck = {"decision:k3"}
    await world.run()
    await world.run()
    world.stuck = set()
    await world.run()
    assert world.pages == ["", "decision:k2", "decision:k2"]
    assert world.purged == [["decision:k1", "decision:k2"], ["decision:k3"], ["decision:k3"]]
    assert [s["memory_id"] for s in world.audited] == [M3]


async def test_a_row_kept_under_a_cause_that_is_not_a_privacy_one_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person pinned the residue row, whose purge recorded a cause that is not a privacy
    one. Fails when the row is purged, or when its history loses the texts the extractor
    wrote: only a privacy removal takes them from a row that stays."""
    world = _Pass(
        monkeypatch,
        _version("decision:k1", M1, version=OLD - 1, actor=SYNC_WORKER_ACTOR, sha=MINED),
        _version("decision:k1", M1, actor=SYNC_WORKER_ACTOR, sha=KEPT),
        _edge("decision:k1", M1, cause="source_retired"),
    )
    world.head("decision:k1", M1, pinned=True, content_sha256=KEPT)
    await world.run()
    assert world.purged == [] and world.redacted == [] and world.audited == []
