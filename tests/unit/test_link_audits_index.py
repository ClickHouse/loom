"""What a draw of audit samples reads, on clickhouse-local over the production tables: each
arm of the candidates statement reads a key range of `item_links` from its position and
stops once it holds its links, so what it reads follows how densely the version asserts
the namespace's links, not how many links the namespace holds; the keyed check of the
links it found reads the owners' granules alone; the draw's starts read the source's
namespace alone; and the one authority rule over the real links read, for an extractor
version the serving index does not list.

The draw's starts are one read of the source's live documents, kept an hour per source
and replica. With `STARTS_DOCUMENTS` raised to 1,000,000 in its eleven parts, the
`elapsed_ns` clickhouse-local reports beside the rows the read read
(`KeptCH.rows_read` reads the same progress line) was 20 to 35 ms; the first draw of the
hour pays it (docs/architecture/links.md#extractor-audits).

A defect these fail on: an arm read under FINAL, which reads its whole key range, an arm
without the key's owner condition, an arm that reads past the links it needs, a check
that reads past its owners, a starts read past the source's namespace, and an old
version of an extractor, which the index no longer lists, served strong."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import link_audits, source_profile
from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, LinkScope, authority_terms
from server.knowledge.domain.addresses import key
from server.knowledge.domain.item_links import Authority, Basis, ItemRef, LinkAssertion
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import item_links
from server.knowledge.store import link_audits as store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.item_links import link_row
from tests.fixtures.links.index_analysis import key_read
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.clickhouse_local import KeptCH, ddl
from tests.unit.item_link_rows import AT, ORG, insert, writer

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

NS = "eng"
X = "extractor:tickets/ticket_refs@2"
OWNERS = 10_000
# The rows of one granule of `item_links` (its `index_granularity`).
GRANULE = 1_024


def _owner(i: int) -> str:
    return f"https://tracker.example.com/OPS/{i:06d}"


def _links(asserter: str) -> str:
    """100,000 links over 10,000 owners, ten each, `asserter` the SQL of each one's
    asserter by its `number`, written as one part."""
    return (
        "INSERT INTO loom.item_links (org, namespace, owner_uri, asserter, relation, "
        "from_address, to_address, from_key, to_key, basis, authority, asserted_revision, "
        "asserted_at, actor, source_class) "
        f"SELECT '{ORG}', '{NS}', concat('https://tracker.example.com/OPS/', "
        "leftPad(toString(intDiv(number, 10)), 6, '0')), "
        f"{asserter}, 'references', concat('https://tracker.example.com/OPS/', "
        "leftPad(toString(intDiv(number, 10)), 6, '0')), "
        "concat('https://tracker.example.com/REF/', toString(number)), cityHash64(number, 0), "
        "cityHash64(number, 1), 'stated', 'strong', 1, now64(3), 'worker:sync', 'derived' "
        f"FROM numbers({OWNERS * 10})"
    )


# Nine links in ten asserted by the extractor, the tenth by a field.
LINKS = _links(f"if(number % 10 = 9, 'field:parent', '{X}')")
# One link in a hundred asserted by the extractor, the others by seven other extractors.
SPARSE_LINKS = _links(
    f"if(number % 100 = 0, '{X}', concat('extractor:wiki/page_refs', toString(number % 7), '@1'))"
)


class Sent:
    """A client that records each statement and answers none."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[Any]:
        self.sent.append((sql, params or {}))
        return []


# The lines a branching plan draws its tree with, which `key_read` reads past.
_TREE = str.maketrans("│├└─", "    ")


class Plans:
    """`key_read`'s client over the kept database: each row of a read as a tuple, its
    text without the plan's tree lines."""

    def __init__(self, ch: KeptCH) -> None:
        self.path = ch.path

    def query(self, sql: str, parameters: dict[str, Any]) -> SimpleNamespace:
        rows = clickhouse_local.run([], sql, parameters, path=self.path)
        return SimpleNamespace(
            result_rows=[tuple(str(v).translate(_TREE) for v in r.values()) for r in rows]
        )


async def _statement(arms: list[store.Position]) -> tuple[str, dict[str, Any]]:
    client = Sent()
    await store.candidates(ORG, NS, X, arms, ["0" * 16], per=4, ch=client)  # type: ignore[arg-type]
    [sent] = client.sent
    return sent


async def test_draw_reads_key_ranges(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("item_links"), LINKS)
    arms = [store.Position(_owner(i)) for i in range(0, OWNERS, OWNERS // 20)]

    # The key selects every granule from the arm's owner on: the limit stops the read.
    read = key_read(Plans(ch), *await _statement(arms[3:4]))
    assert read.keys[:3] == ["org", "namespace", "owner_uri"], read
    # Each arm reads at most two granules wherever it starts, the last one included.
    for arm in (arms[0], arms[3], arms[-1], store.Position(_owner(OWNERS - 1))):
        sql, params = await _statement([arm])
        assert ch.rows_read(sql, params) <= 2 * GRANULE, arm
    whole = await _statement(arms)
    assert ch.rows_read(*whole) < 50 * GRANULE

    # The links found, checked by their owners: those owners' granules alone.
    found = await store.candidates(ORG, NS, X, arms, [], per=4, ch=ch)
    owners = sorted({str(r["owner_uri"]) for r in found})
    assert len(found) == 4 * len(arms) and len(owners) == len(arms)
    live = await store.live_samples(ORG, NS, X, owners, ch=ch)
    assert {str(r["sample_id"]) for r in found} <= live
    check = Sent()
    await store.live_samples(ORG, NS, X, owners, ch=check)  # type: ignore[arg-type]
    [(sql, params)] = check.sent
    assert ch.rows_read(sql, params) <= 2 * GRANULE * len(owners)


async def test_a_sparse_version_s_arms_read_on_to_its_links(tmp_path: Path) -> None:
    """Where the version asserts one link in a hundred, an arm reads on in key order past
    the other extractors' links until it holds its four: more granules than where it
    asserts most of them, still a bounded few wherever it starts."""
    ch = KeptCH(tmp_path, ddl("item_links"), SPARSE_LINKS)
    arms = [store.Position(_owner(i)) for i in range(0, OWNERS, OWNERS // 20)]
    for arm in arms:
        sql, params = await _statement([arm])
        assert ch.rows_read(sql, params) <= 16 * GRANULE, arm
    found = await store.candidates(ORG, NS, X, arms, [], per=4, ch=ch)
    assert len(found) == 4 * len(arms)


# The live documents of the source a starts read covers, written in STARTS_PARTS parts;
# raised to 1,000,000 to time the read.
STARTS_DOCUMENTS = 110_000
STARTS_PARTS = 11
SOURCE_TAG = "source:tickets"


def _documents(namespace: str, first: int, n: int) -> str:
    """`n` documents of `namespace` from the `first`th, the sync's under SOURCE_TAG."""
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, "
        "actor, revision) "
        f"SELECT '{ORG}', '{namespace}', concat('https://tracker.example.com/OPS/', "
        f"leftPad(toString(number), 7, '0')), 'text', ['{SOURCE_TAG}'], 1, "
        f"'{SYNC_WORKER_ACTOR}', 1 FROM numbers({first}, {n})"
    )


async def test_the_starts_read_reads_the_source_s_namespace_alone(tmp_path: Path) -> None:
    """The starts read reads the live documents of the source's namespace under FINAL, by
    the table key's (org, namespace) prefix, and answers the first of them by hash: its
    cost follows the namespace's documents, never another namespace's."""
    part = STARTS_DOCUMENTS // STARTS_PARTS
    ch = KeptCH(
        tmp_path,
        ddl("documents"),
        *(_documents(NS, i * part, part) for i in range(STARTS_PARTS)),
        _documents("ops", 0, STARTS_DOCUMENTS),
    )
    sent = Sent()
    await sources_store.sample_source_uris(ORG, NS, SOURCE_TAG, 100, ch=sent)  # type: ignore[arg-type]
    [(sql, params)] = sent.sent
    assert ch.rows_read(sql, params) <= STARTS_DOCUMENTS + 64
    starts = await sources_store.sample_source_uris(ORG, NS, SOURCE_TAG, 100, ch=ch)
    assert len(starts) == 100 and starts == await sources_store.sample_source_uris(
        ORG, NS, SOURCE_TAG, 100, ch=ch
    )


# --- an extractor version the serving index does not list --------------------------------

SRC = KnowledgeSource(ORG, NS, "tickets", "linear", "11111111-2222-4333-8444-000000000001")
SEED = "https://tracker.example.com/OPS/1"
V3: dict[str, Any] = {
    "id": "ticket_refs",
    "version": 3,
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}


def _row(to: str, asserter: str) -> dict[str, Any]:
    a = LinkAssertion("references", SEED, to, Basis.STATED, Authority.STRONG, asserter)
    return link_row(ItemRef(ORG, NS, SEED, 1), a, writer("sync"), asserted_at=AT, version=1)


async def test_unlisted_version_reads_lead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """v2 of the source's extractor, its rows stored strong, has 60 labels, 51 correct:
    below the floor. The profile now runs v3, which passed its audit, and no backfill
    has re-derived v2's rows. The links read serves v2's rows as leads, and drops them
    from a read of strong links, while v3's rows read strong; with the serving state
    unread, every extractor row is a lead."""
    ch = item_link_rows.kept(tmp_path)
    v2, v3 = "extractor:tickets/ticket_refs@2", "extractor:tickets/ticket_refs@3"
    t = "https://tracker.example.com/OPS/{}"
    await insert(
        ch,
        "loom.item_links",
        [_row(t.format(7), v2), _row(t.format(8), v3), _row(t.format(9), "field:parent")],
    )
    labels = [
        {
            "namespace": NS,
            "source_name": "tickets",
            "extractor_id": "ticket_refs",
            "extractor_version": v,
            "correct": correct,
            "incorrect": incorrect,
        }
        for v, correct, incorrect in ((2, 51, 9), (3, 73, 0))
    ]
    profile = StoredProfile(SourceProfile.model_validate({"extractors": [V3]}), version=4)

    async def active_sources_of(org: str) -> list[KnowledgeSource]:
        return [SRC]

    async def read_org(org: str, sources: Any) -> dict[str, StoredProfile]:
        return {SRC.source_id: profile}

    async def org_label_counts(org: str) -> list[dict[str, Any]]:
        return labels

    monkeypatch.setattr(sources_store, "active_sources_of", active_sources_of)
    monkeypatch.setattr(source_profile, "read_org", read_org)
    monkeypatch.setattr(store, "org_label_counts", org_label_counts)
    link_audits._serving.clear()
    downgraded = await link_audits.downgrade_for(ORG, [NS])
    k = key(ORG, SEED)

    async def served(down: Any, authority: str) -> dict[str, str]:
        scope = LinkScope(ORG, (NS,), 0, None, (), None, down)  # type: ignore[arg-type]
        rows = await item_links.end_rows(
            ORG, [k], [NS], pairs=[], direction="both", per_end=10, after={}, ch=ch,
            terms=authority_terms(scope, authority),  # type: ignore[arg-type]
        )  # fmt: skip
        return {r.asserter: r.authority for r in rows}

    assert await served(downgraded, "all") == {v2: "lead", v3: "strong", "field:parent": "strong"}
    assert await served(downgraded, "strong") == {v3: "strong", "field:parent": "strong"}
    assert await served(EVERY_EXTRACTOR, "all") == {
        v2: "lead", v3: "lead", "field:parent": "strong",
    }  # fmt: skip
    assert await served(EVERY_EXTRACTOR, "strong") == {"field:parent": "strong"}
    link_audits._serving.clear()
