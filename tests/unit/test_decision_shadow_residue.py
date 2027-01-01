"""The residue of a decision purge in a namespace's derived shadow
(docs/architecture/decision-lineage.md, "Residue in the derived shadow"): a purge that took
a decision's rows under the namespace's name alone (a build that read no other name, or
one confirmed before the purge took both names) wrote the key's edges `deleted` and left
the rows a labelled write stored in the shadow. The lineage worker's pass finds such a row
by the shadow's history and the key's edges, read on clickhouse-local, and purges it there
as the purge of both names would, over fakes of the purge, the head read and the audit:
a key with an edge standing, one a decision move wrote `deleted`, another incarnation's
and a row written in the last hour are no residue; a served row a person stands behind
stays unless a provider's terms or the orphaned purge took the decision; a served row
whose author is not read waits; a purge is put off while the mutation tables are behind,
goes over the head version the pass judged and leaves a key written since; each head the
purge took is audited under its row's label; the page's cursor and the leg's schedule."""

from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import audit_label, leases, org_registry
from server.core import ch as ch_mod
from server.core.naming import shadow_of
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import decision_cascade as dc
from server.memory.app import decision_lineage, decision_purge, decision_residue
from server.memory.domain.lineage import EXTRACTOR_AGENT, MOVED_CAUSE, ORPHANED_CAUSE
from server.memory.store import decision_sources
from server.observability import audit
from server.settings import settings
from server.workers import pass_context
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "acme", "eng"
SHADOW = shadow_of(NS)
M1, M2, M3, M4, M5, M6, M7, M9 = (f"00000000-0000-0000-0000-0000000000a{i}" for i in "12345679")
# a version written long before any pass: the writer's clock in nanoseconds
OLD = 1_700_000_000_000_000_000


def _version(key: str, memory_id: str, *, namespace: str = SHADOW, version: int = OLD) -> str:
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, value, version, memory_id, source_trace) VALUES"
        f" ('{ORG}', '{namespace}', '{EXTRACTOR_AGENT}', '-', '-', '{key}', 'decision',"
        f" 'Decided.', {version}, '{memory_id}', '')"
    )


def _edge(
    key: str,
    memory_id: str,
    *,
    state: str = "deleted",
    cause: str = "retention",
    uri: str = "",
    docs: str = "docs",
) -> str:
    """An edge of `key` under NS: by default the address-less row a purge's confirm
    writes."""
    return (
        "INSERT INTO loom.decision_sources (org, namespace, agent, user_id, session_id,"
        " memory_key, doc_namespace, source_uri, memory_id, origin, item_type, state, cause,"
        f" version) VALUES ('{ORG}', '{NS}', '{EXTRACTOR_AGENT}', '-', '-', '{key}', '{docs}',"
        f" '{uri}', '{memory_id}', 'meeting', 'meeting_notes', '{state}', '{cause}', 4)"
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
        pinned=False,
        verified_by="",
        verified_sha256="",
        content_sha256="sha",
        value="Decided.",
        tags=["decision"],
        label_set_id=7,
        reach_removed=[],
        input_namespaces=[],
    )
    base.update(over)
    return SimpleNamespace(**base)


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
    """One namespace's turn of the lineage worker over the shadow's history and the
    key's edges on clickhouse-local, the backfill and the cascade's candidates standing
    in for none, and fakes of what the pass reads of the heads and authors and of the
    purge under the key's other name and the audit it writes. `moved`: the keys whose head
    a write moved since the pass read it, which the purge answers with HeadsMoved."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *rows: str) -> None:
        self.local = LocalCH(ddl("memory_versions"), ddl("decision_sources"), *rows)
        self.clock = _Clock()
        self.heads: dict[str, SimpleNamespace] = {}
        self.authors: dict[str, str] = {}
        self.author_reads: list[list[str]] = []
        self.purged: list[list[str]] = []
        self.held: list[dict[str, int]] = []
        self.audited: list[dict[str, Any]] = []
        self.pages: list[str] = []  # the `after` of each page read
        self.moved: set[str] = set()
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

        async def content_authors_of(org: str, ns: str, rows: Any) -> dict[str, str]:
            self.author_reads.append([r.memory_key for r in rows])
            return {
                r.memory_key: self.authors[r.memory_key]
                for r in rows
                if r.memory_key in self.authors
            }

        async def purge_other_name(org: str, keys: Any, **kw: Any) -> list[Any]:
            names = [k[4] for k in keys]
            if moved := sorted(self.moved & set(names)):
                raise decision_purge.HeadsMoved(moved)
            self.purged.append(names)
            self.held.append(dict(kw.get("held_at") or {}))
            for name in names:
                self.heads.pop(name, None)
            # the rows there go; the key's `deleted` edges stay
            self.local.setup = [
                st
                for st in self.local.setup
                if not (
                    st.startswith("INSERT INTO loom.memory_versions")
                    and any(f"'{name}'" in st for name in names)
                )
            ]
            return list(keys)

        async def emit_many(event_type: str, **kw: Any) -> None:
            self.audited += [{"event": event_type, **s} for s in kw["subjects"]]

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
        monkeypatch.setattr(decision_purge, "mutations_behind", mutations_behind)
        monkeypatch.setattr(decision_lineage, "content_authors_of", content_authors_of)
        monkeypatch.setattr(audit, "emit_many", emit_many)

    def head(self, key: str, memory_id: str, **over: Any) -> SimpleNamespace:
        self.heads[key] = _row(key, memory_id, **over)
        self.authors.setdefault(key, SYNC_WORKER_ACTOR)
        return self.heads[key]

    async def run(self, namespace: str = NS) -> Counter[str]:
        counts: Counter[str] = Counter()
        pass_context.begin(dc.WORKER)
        try:
            await dc.sweep_namespace(ORG, namespace, ("docs",), counts, [])
        finally:
            pass_context.clear()
        return counts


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
    still standing (the cascade judges its row there), one a decision move wrote
    `deleted` (the decision lives on where it moved), one whose `deleted` edges name
    another incarnation, one with no edge, or one written in the last hour (its edges may
    be on their way) reads as residue, or when rows of the namespace's own name or of
    another org join the page."""
    recent = decision_residue.time.time_ns()
    local = LocalCH(
        ddl("memory_versions"),
        ddl("decision_sources"),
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
    assert [k.memory_key for k in page] == [f"decision:k{i}" for i in range(1, 8)]
    by_key = {k.memory_key: k for k in page}
    assert by_key["decision:k7"].memory_id == M7 and by_key["decision:k7"].version == OLD
    assert by_key["decision:k2"].standing_edges == 1
    assert sorted(by_key["decision:k7"].purges) == [(M7, "retention"), (M7, "rolling_expired")]
    settled = recent - decision_residue.SETTLE_NS
    causes = {k.memory_key: decision_residue.residue_cause(k, settled) for k in page}
    assert causes == {
        "decision:k1": "retention",
        "decision:k2": None,
        "decision:k3": None,
        "decision:k4": None,
        "decision:k5": None,
        "decision:k6": None,
        "decision:k7": "rolling_expired",
    }
    cut = await decision_sources.shadow_keys(ORG, NS, 2, ch=local)
    assert [k.memory_key for k in cut] == ["decision:k1", "decision:k2"]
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
    pass, when a read that finished reads again before the forced interval, when a
    shadow's own name (a discovery may list it) reads a page, or when the leg runs with
    the cascade off."""
    monkeypatch.setattr(decision_residue, "PAGE_KEYS", 2)
    world = _Pass(
        monkeypatch,
        *_residue("decision:k1", M1),
        *_residue("decision:k2", M2),
        *_residue("decision:k3", M3),
    )
    await world.run()
    await world.run()
    await world.run()  # the last page was not cut: the read finished
    assert world.pages == ["", "decision:k2"]
    assert world.purged == [["decision:k1", "decision:k2"], ["decision:k3"]]
    await world.run(SHADOW)
    assert world.pages == ["", "decision:k2"]
    monkeypatch.setattr(settings, "decision_cascade_enabled", False)
    world.clock.wall += dc.FORCED_SWEEP_EVERY.total_seconds()
    await world.run()
    assert world.pages == ["", "decision:k2"]
