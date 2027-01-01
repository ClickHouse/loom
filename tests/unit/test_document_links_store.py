"""The statements of `loom.document_links`: every value bound, every read bounded but the
decision-link planner's (which must reach every edge of its keys), reverse reads keyed by
the reverse table and decided on the edges, paging column by column, and a new version
that carries every column of the one it replaces.

A defect these fail on: a caller's address spliced into SQL; a reverse read that trusts
the reverse table's rows (an ended or re-targeted edge read as live) or a key collision;
a tuple comparison the primary index cannot prune; a reverse read whose key list outgrows
a form field, or that reads more than its limit across statements; a document's edge read
that takes fewer edges than the document can hold, whose next write links an unread
target again; a read-on read whose keys are cut after the edges are checked, or compared
past its cursor as a tuple, or that merges in blocks wider than a granule of the reverse
table, or whose edges at its keys keep a scrubbed or colliding edge; a version that drops
a column, which reads back as its default; an insert whose retry never reaches the
reverse view; a UUID cursor that cannot be compared as text."""

from __future__ import annotations

import re
import uuid
from itertools import count
from typing import Any

import pytest

from server.core import ch_params, ch_writes
from server.knowledge.domain import document_links as rules
from server.knowledge.domain.decision_links import DECISIONS_MAX
from server.knowledge.store import document_links as store
from server.settings.catalog import DERIVED_FROM_CEILING, REPLACES_CEILING
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import ddl

ORG, NS, URI = "acme-org", "docs-ns", "kb/page.md"
SOURCE = "kb/source.md"
EDGE = "0f4e6b0a-5d7e-4c1a-9a51-3c0d6c9b2e11"


def _row(**over: Any) -> store.LinkRow:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": URI,
        "kind": "derived_from",
        "edge_id": EDGE,
        "target_namespace": NS,
        "target_uri": SOURCE,
        "target_key": rules.target_key(ORG, NS, SOURCE),
        "target_revision": 3,
        "target_sha256": "h3",
        "target_revision_now": 3,
    }
    return store.link_row(**(fields | over))


async def _every_read(ch: RecordingCH) -> None:
    key = (NS, URI, "derived_from", EDGE)
    await store.of_documents(ORG, [(NS, URI)], ch=ch)
    await store.of_documents(ORG, [(NS, URI)], include_ended=True, ch=ch)
    await store.naming(ORG, [(NS, SOURCE)], kind="derived_from", limit=10, ch=ch)
    await store.reverse_keys(ORG, [(NS, SOURCE)], kind="derived_from", per_target=101, ch=ch)
    await store.edges_at(ORG, {(NS, SOURCE): [(NS, URI, EDGE)]}, kind="derived_from", ch=ch)
    await store.indexed_keys(ORG, [_row()], ch=ch)
    await store.next_org(ORG, ch=ch)
    await store.slice_end(ORG, key, 100, ch=ch)
    await store.page(ORG, key, key, n=100, ch=ch)


@pytest.mark.asyncio
async def test_every_read_binds_its_values_and_carries_a_limit() -> None:
    ch = RecordingCH(strict=False)
    await _every_read(ch)
    assert len(ch.calls) == 9
    for s in ch.calls:
        for value in (ORG, NS, URI, SOURCE, EDGE):
            assert value not in s.sql, (value, s.sql)
        assert "LIMIT" in s.sql, s.sql


@pytest.mark.asyncio
async def test_a_reverse_read_takes_keys_from_the_view_and_decides_on_the_edges() -> None:
    ch = RecordingCH(strict=False)
    await store.naming(ORG, [(NS, SOURCE)], kind="derived_from", limit=10, ch=ch)
    (s,) = ch.calls
    assert f"FROM {store.TABLE} FINAL" in s.sql
    assert f"FROM {store.TARGETS_TABLE}" in s.sql
    assert "(target_namespace, target_uri) IN {targets:" in s.sql
    assert s.params["keys"] == [(NS, rules.target_key(ORG, NS, SOURCE))]
    assert s.params["targets"] == [(NS, SOURCE)]


@pytest.mark.asyncio
async def test_a_documents_edge_read_takes_every_edge_it_can_hold() -> None:
    """Every kind at its ceiling, whatever the settings are now: replaces counts twice, as
    the field and the frontmatter each name up to the setting and `plan_replaces` links
    both, by address."""

    def named(i: int) -> rules.ResolvedFacts:
        uri = f"kb/{i}.md"
        return rules.ResolvedFacts(NS, uri, rules.target_key(ORG, NS, uri), "-")

    ids = count(1)
    replaces = rules.plan_replaces(
        [],
        field=[named(i) for i in range(REPLACES_CEILING)],
        frontmatter=[named(i) for i in range(REPLACES_CEILING, 2 * REPLACES_CEILING)],
        new_id=lambda: str(next(ids)),
    )
    held = DERIVED_FROM_CEILING + len(replaces.newly_replaced()) + DECISIONS_MAX
    ch = RecordingCH(strict=False)
    kinds = ("derived_from", "replaces", "rests_on")
    await store.of_documents(ORG, [(NS, URI)], kinds=kinds, ch=ch)
    (s,) = ch.calls
    assert s.params["n"] == held == store.EDGES_PER_DOCUMENT


@pytest.mark.asyncio
async def test_a_read_on_read_takes_its_keys_before_any_edge_is_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keys come from the reverse table's own newest versions, the first `per_target` of
    each target key in key order, past the cursor compared column by column; each target
    gets the keys of its target key, a colliding one too."""
    other = (NS, "kb/other.md")
    key = rules.target_key(ORG, NS, SOURCE)

    def keys(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "target_namespace": NS,
                "target_key": key,
                "namespace": NS,
                "source_uri": u,
                "edge_id": uuid.UUID(EDGE),
            }
            for u in ("kb/a.md", "kb/b.md")
        ]

    ch = RecordingCH().on(f"FROM {store.TARGETS_TABLE} FINAL", keys)
    monkeypatch.setattr(rules, "target_key", lambda org, ns, uri: key)  # the two collide
    after = (NS, "kb/0.md", EDGE)
    got = await store.reverse_keys(
        ORG, [(NS, SOURCE), other], kind="derived_from", per_target=2, after=after, ch=ch
    )
    (s,) = ch.calls
    sql = " ".join(s.sql.split())
    assert f"FROM {store.TARGETS_TABLE} FINAL" in sql and store.TABLE + " " not in sql
    assert (
        "ORDER BY target_namespace, target_key, kind, namespace, source_uri, edge_id"
        " LIMIT {each:UInt32} BY target_namespace, target_key LIMIT {n:UInt32}"
        " SETTINGS max_threads = 1, max_block_size = 1024"
    ) in sql
    assert "tombstoned_at IS NULL" in sql
    assert (
        "(namespace > {a0:String} OR (namespace = {a0:String} AND (source_uri > {a1:String}"
        " OR (source_uri = {a1:String} AND edge_id > {a2:UUID}))))"
    ) in sql
    assert not re.search(r"\(namespace, source_uri(, edge_id)?\)\s*>", sql)
    assert (s.params["each"], s.params["n"], s.params["keys"]) == (2, 2, [(NS, key)])
    assert (s.params["a0"], s.params["a1"], s.params["a2"]) == after
    taken = [(NS, "kb/a.md", EDGE), (NS, "kb/b.md", EDGE)]
    assert got == {(NS, SOURCE): taken, other: taken}


def test_a_reverse_read_merges_in_blocks_of_one_granule_of_the_reverse_table() -> None:
    """Fails when the reverse table's granule changes and the read's block does not: a
    wider block reads past the read's limit, a narrower one only adds blocks."""
    block = re.search(r"max_block_size = (\d+)", rules.REVERSE_IN_ORDER)
    assert block is not None
    granule = re.findall(r"index_granularity = (\d+)", ddl("document_link_targets"))
    assert granule == [block[1]]


@pytest.mark.asyncio
async def test_a_keys_or_resting_read_of_several_target_keys_keeps_its_threads() -> None:
    """Fails when a keys read (LIMIT BY each target key) or a resting read (its rows sorted
    by document) of several target keys runs on one thread: either reads every row of each
    key past its cursor however it runs, so one thread only slows it. Each of them takes
    the settings for one key, for two neither does."""
    ch = RecordingCH(strict=False)
    one, two = [(NS, SOURCE)], [(NS, SOURCE), (NS, "kb/other.md")]
    decisions = ["decision:0123456789abcdef", "decision:fedcba9876543210"]
    for targets in (one, two):
        await store.reverse_keys(ORG, targets, kind="derived_from", per_target=101, ch=ch)
    for keys in (decisions[:1], decisions):
        await store.resting_pages(ORG, NS, keys, limit=1000, ch=ch)
    tails = [" ".join(s.sql.split()).endswith(rules.REVERSE_IN_ORDER.strip()) for s in ch.calls]
    assert tails == [True, False, True, False]


@pytest.mark.asyncio
async def test_the_edges_at_taken_keys_are_the_live_ones_naming_each_target() -> None:
    """One statement binds every key as one table; an edge whose newest version names
    another address (scrubbed, or a colliding key) or sits at a key taken for another
    target gives nothing, and no key reads nothing."""
    assert await store.edges_at(ORG, {(NS, SOURCE): []}, kind="derived_from") == []
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    rows = [
        dict(_row(edge_id=first)),
        dict(_row(edge_id=second, target_uri="kb/elsewhere.md")),
        dict(_row(edge_id=second, source_uri="kb/other.md")),
    ]
    keys = {
        (NS, SOURCE): [(NS, URI, first), (NS, URI, second)],
        (NS, "kb/x.md"): [(NS, "kb/other.md", second)],
    }
    ch = RecordingCH().on(f"FROM {store.TABLE} FINAL", rows)
    got = await store.edges_at(ORG, keys, kind="derived_from", ch=ch)
    assert [(e["source_uri"], e["edge_id"]) for e in got] == [(URI, first)]
    (s,) = ch.calls
    sql = " ".join(s.sql.split())
    assert "(namespace, source_uri, edge_id) IN (SELECT tupleElement(p, 1) AS namespace" in sql
    assert "tombstoned_at IS NULL" in sql and s.params["n"] == 3
    many = {(NS, SOURCE): [(NS, f"kb/{i:05}.md", EDGE) for i in range(3_000)]}
    ch = RecordingCH(strict=False)
    await store.edges_at(ORG, many, kind="derived_from", ch=ch)
    (s,) = ch.calls
    bound = [p for p in s.params if p.startswith("at")]
    assert len(bound) > 1 and all(ch_params.fits(s.params[p]) for p in bound)


@pytest.mark.asyncio
async def test_a_long_reverse_read_fits_both_fields_and_stops_at_its_limit() -> None:
    """A short address renders a key wider than itself: every statement's keys and
    addresses fit a form field, and `limit` bounds the edges of all of them."""
    targets = [("n", str(i)) for i in range(8_000)]
    ch = RecordingCH(strict=False)
    await store.naming(ORG, targets, kind="derived_from", limit=10, ch=ch)
    assert len(ch.calls) > 2
    assert all(ch_params.fits(s.params[p]) for s in ch.calls for p in ("keys", "targets"))
    assert [t for s in ch.calls for t in s.params["targets"]] == sorted(targets)

    def three(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [dict(_row(edge_id=str(uuid.uuid4()))) for _ in range(min(3, params["limit"]))]

    ch = RecordingCH().on(f"FROM {store.TABLE} FINAL", three)
    assert len(await store.naming(ORG, targets, kind="derived_from", limit=5, ch=ch)) == 5
    assert [s.params["limit"] for s in ch.calls] == [5, 2]


@pytest.mark.asyncio
async def test_a_reverse_read_with_no_limit_takes_every_statements_edges() -> None:
    """The decision-link planner's read: no statement carries a limit and none is left
    unread, so no document resting on a key it plans is left out."""
    targets = [("n", f"decision:{i:016x}") for i in range(8_000)]

    def three(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [dict(_row(edge_id=str(uuid.uuid4()))) for _ in range(3)]

    ch = RecordingCH().on(f"FROM {store.TABLE} FINAL", three)
    got = await store.naming(ORG, targets, kind="rests_on", limit=None, ch=ch)
    assert len(ch.calls) > 2 and len(got) == 3 * len(ch.calls)
    assert all("LIMIT" not in s.sql and "limit" not in s.params for s in ch.calls)
    assert [t for s in ch.calls for t in s.params["targets"]] == targets


@pytest.mark.asyncio
async def test_paging_compares_the_key_column_by_column() -> None:
    ch = RecordingCH(strict=False)
    key = (NS, URI, "derived_from", EDGE)
    await store.slice_end(ORG, key, 100, ch=ch)
    await store.page(ORG, key, key, n=100, ch=ch)
    end, page = ch.calls
    for s in (end, page):
        assert not re.search(r"\(namespace, source_uri, kind, edge_id\)\s*[<>]", s.sql)
        assert "namespace > {slice_after_0:String}" in s.sql
    assert "FINAL" not in end.sql and "FINAL" in page.sql
    assert "upto" not in " ".join(end.params) and page.params["slice_upto_3"] == EDGE


@pytest.mark.asyncio
async def test_keys_read_back_as_text() -> None:
    edge = uuid.UUID(EDGE)
    raw = {"namespace": NS, "source_uri": URI, "kind": "derived_from", "edge_id": edge}
    ch = RecordingCH().on("SELECT DISTINCT", [raw]).on("OFFSET", [raw])
    assert await store.indexed_keys(ORG, [_row()], ch=ch) == {(NS, URI, "derived_from", EDGE)}
    assert await store.slice_end(ORG, None, 10, ch=ch) == (NS, URI, "derived_from", EDGE)
    (lookup, _) = ch.calls
    assert lookup.params["n"] == 1


@pytest.mark.asyncio
async def test_a_scrubbed_edge_is_not_looked_up_in_the_reverse_table() -> None:
    ch = RecordingCH(strict=False)
    assert await store.indexed_keys(ORG, [_row(target_key=0)], ch=ch) == set()
    assert ch.calls == []


def test_a_new_version_carries_every_column_and_is_versioned_past_its_prior() -> None:
    prior = _row(actor="human:ada", user_id="ada", agent="writer", session_id="s1")
    later = store.link_row(prior, state="revised", target_revision_now=4)
    assert tuple(later) == store.COLUMNS
    assert later["version"] > prior["version"]
    assert (later["state"], later["target_revision_now"]) == ("revised", 4)
    kept = set(store.COLUMNS) - {"state", "target_revision_now", "checked_at", "version"}
    assert {c: later[c] for c in kept} == {c: prior[c] for c in kept}  # type: ignore[literal-required]


class _InsertCH:
    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any] | None]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.inserts.append((table, rows, settings))


@pytest.mark.asyncio
async def test_an_insert_reaches_the_reverse_view_on_a_retry() -> None:
    ch = _InsertCH()
    row = _row()
    await store.insert([row], ch=ch)  # type: ignore[arg-type]
    await store.insert([], ch=ch)  # type: ignore[arg-type]
    ((table, rows, settings),) = ch.inserts
    assert (table, rows) == (store.TABLE, [dict(row)])
    assert settings == ch_writes.mirrored_insert_settings()
