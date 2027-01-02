"""The shard twins of main's joined, term and stack reads
(server/knowledge/store/shard_{tables,terms,turns,parses,links}.py and
`stack_knowledge.content_collect`). On clickhouse-local: a per-document row is read beside
its document's newest landed live head (a deleted one's too, when asked) at a version whose
head row holds a key, so an erased version's row is never returned; the ranking keeps a
posting only at its document's newest live version and scores it as main's does; the term
counts sum a namespace's unmerged slices. A scan finds no op, worker, boot step or CLI
command reaching the twins. On fakes: the stack's marked read searches the namespace and its
plan's mirrors by the vector leg alone and chooses its hits as `collect` does.
tests/integration/test_shard_twins_pg.py compares each twin with main's read after a
cutover."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import bm25
from server.knowledge.app import field_masking, hit_documents
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import content_postings as postings
from server.knowledge.store import shard_reads, shard_tables, shard_terms
from server.memory.app import stack_knowledge
from tests.unit.test_content_search import SearchShard, _head
from tests.unit.test_shard_reads import PLACED
from tests.unit.test_vector_leg import NS, ORG, needs_ch

ROOT = Path(__file__).resolve().parents[2]
ALPHA = postings.term_id("alpha")


class TwinShard(SearchShard):
    TABLES = (*SearchShard.TABLES, "discussion_turns", "term_df")


@pytest.fixture
def shard(tmp_path: Path) -> TwinShard:
    found = TwinShard(tmp_path)
    found.insert("placement", [PLACED])
    return found


def _key(n: int) -> bytes:
    """Document `n`'s key, whose first 8 bytes, a posting's key, read `n`."""
    return n.to_bytes(8, "big") + bytes(8)


def _version(n: int, cv: int, hv: int, state: str = "live", *, key: bool = True) -> dict[str, Any]:
    """A head row of document `n` at content version `cv`, head version `hv`."""
    return _head(
        n,
        version=hv,
        doc_key=_key(n),
        content_version=cv,
        state=state,
        wrapped_key=b"k" * 40 if key else b"",
    )


def _heads(shard: TwinShard) -> None:
    """Document 1 live; 2 deleted; 3 live at 103, its version 50 erased; 4 live at 104
    under a withdrawn 105."""
    shard.insert(
        "heads",
        [
            _version(1, 101, 1),
            _version(2, 102, 1),
            _version(2, 102, 2, "deleted"),
            _version(3, 50, 1, "erased", key=False),
            _version(3, 103, 2),
            _version(4, 104, 1),
            _version(4, 105, 2, "withdrawn"),
        ],
    )


def _turn(n: int, cv: int) -> dict[str, Any]:
    return {
        "org_id": ORG,
        "ns_id": NS,
        "doc_key": _key(n),
        "content_version": cv,
        "org": "acme",
        "namespace": "docs",
        "source_uri": f"doc://{n}",
        "revision": 1,
        "kind": "meeting",
        "item_type": "call",
        "time_precision": "turn",
        "version": 1,
    }


async def _joined(shard: TwinShard, *, deleted: bool = False) -> list[str]:
    sql = shard_tables.joined_sql("discussion_turns", ("source_uri", "revision"), deleted=deleted)
    answer = await shard_reads.run(
        shard, shard_reads.placed(sql.replace("{owned}", "")), {"org_id": ORG, "ns": [NS]}, {}
    )
    return sorted(str(r["source_uri"]) for r in answer.rows)


@needs_ch
async def test_a_row_is_read_beside_a_live_head_at_a_version_that_holds_a_key(
    shard: TwinShard,
) -> None:
    _heads(shard)
    shard.insert("discussion_turns", [_turn(1, 101), _turn(2, 102), _turn(3, 50), _turn(4, 104)])
    assert await _joined(shard) == ["doc://1", "doc://4"]
    assert await _joined(shard, deleted=True) == ["doc://1", "doc://2", "doc://4"]


@needs_ch
async def test_the_ranking_keeps_a_posting_only_at_its_documents_newest_live_version(
    shard: TwinShard,
) -> None:
    _heads(shard)

    def posting(n: int, cv: int, count: int) -> dict[str, Any]:
        row = postings.Posting(ORG, NS, ALPHA, 0, n, cv, 0, count, 12, 1, 0, 0)
        return row._asdict()

    shard.insert(
        "postings",
        [posting(1, 101, 2), posting(2, 102, 1), posting(3, 50, 3), posting(4, 104, 1)],
    )
    sql = shard_terms.ranked_sql(1, shared_only=False, include_hidden=False)
    params = {
        "org_id": ORG,
        "ns": [NS],
        "terms": [ALPHA],
        "r_t0": ALPHA,
        "idfs": [1.5],
        "avgdl": 10.0,
        "window": 10,
    }
    answer = await shard_reads.run(
        shard, shard_reads.placed(sql.replace("{owned}", "")), params, {}
    )
    found = [(str(r["source_uri"]), float(r["lexical"])) for r in answer.rows]
    assert [uri for uri, _ in found] == ["doc://1", "doc://4"]
    for (_, score), tf in zip(found, (2, 1), strict=True):
        assert score == pytest.approx(bm25.term(tf, 1.5, dl=12, avgdl=10.0), rel=1e-6)


@needs_ch
async def test_the_term_counts_sum_a_namespaces_slices(shard: TwinShard) -> None:
    def counted(term: int, level: int, chunks: int, posted: int) -> dict[str, Any]:
        return {
            "org_id": ORG,
            "ns_id": NS,
            "term": term,
            "level": level,
            "chunks": chunks,
            "postings": posted,
        }

    shard.insert(
        "term_df",
        [
            counted(postings.CORPUS_TERM, 0, 2, 20),
            counted(postings.CORPUS_TERM, 0, 1, 5),
            counted(ALPHA, 3, 2, 2),
            counted(ALPHA, 7, -1, -1),
        ],
    )
    params = {"org_id": ORG, "ns": [NS], "terms": [postings.CORPUS_TERM, ALPHA]}
    answer = await shard_reads.run(shard, shard_reads.placed(shard_terms.COUNTS), params, {})
    found = {int(r["term"]): (int(r["chunks"]), int(r["postings"])) for r in answer.rows}
    assert found == {postings.CORPUS_TERM: (3, 25), ALPHA: (1, 1)}


_TWINS = ("shard_tables", "shard_terms", "shard_turns", "shard_parses", "shard_links")
_NAMES = ("content_collect", "content_source_states")


def test_no_op_worker_boot_step_or_cli_command_reaches_the_twins() -> None:
    """The twins are imported by each other alone, and the stack's twin and its source
    states are named only where they are defined and where the one calls the other: the
    content tier's switch routes main's callers to them."""
    twin_files = {f"server/knowledge/store/{name}.py" for name in _TWINS}
    importers: dict[str, set[str]] = {}
    named: dict[str, set[str]] = {}
    for path in (ROOT / "server").rglob("*.py"):
        where = str(path.relative_to(ROOT))
        text = path.read_text()
        for name in _TWINS:
            if re.search(
                rf"\b(import {name}\b|store\.{name}\b|store import [^\n]*\b{name}\b)", text
            ):
                importers.setdefault(name, set()).add(where)
        for name in _NAMES:
            if re.search(rf"\b{name}\b", text):
                named.setdefault(name, set()).add(where)
    outside = {name: found - twin_files for name, found in importers.items() if found - twin_files}
    assert outside == {"shard_tables": {"server/knowledge/app/hit_documents.py"}}
    assert named == {
        "content_collect": {"server/memory/app/stack_knowledge.py"},
        "content_source_states": {
            "server/knowledge/app/hit_documents.py",
            "server/memory/app/stack_knowledge.py",
        },
    }


def _hit(uri: str, chunk: int, score: float, namespace: str = "docs") -> Any:
    return SimpleNamespace(
        namespace=namespace,
        source_uri=uri,
        chunk=chunk,
        text=f"text of {uri}",
        tags=[],
        content_version=1,
        score=score,
        source_class="",
        revision=1,
        noise=False,
    )


async def test_the_marked_stack_read_searches_the_plans_mirrors_by_the_vector_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mirror = "acl-" + "a" * 24
    plan = ReadPlan("acme", sources={(mirror, "s1"): "docs"})
    plan.marked = True
    asked: list[dict[str, Any]] = []
    hits = [_hit("doc://a", 0, 0.9), _hit("doc://b", 0, 0.8, mirror), _hit("doc://c", 1, 0.7)]

    async def search(org: str, namespaces: list[str], query: str, principals: Any, **kw: Any):
        asked.append({"namespaces": namespaces, "query": query, **kw})
        return SimpleNamespace(hits=hits[: kw["limit"]], coverage=[])

    async def mask_texts(org: str, texts: Any, *args: Any, **kw: Any) -> list[tuple[str, ...]]:
        return [tuple(values) for _, values in texts]

    async def source_states(org: str, found: Any) -> dict[tuple[str, str], str]:
        return {}

    monkeypatch.setattr(stack_knowledge.content_search, "search", search)
    monkeypatch.setattr(field_masking, "mask_texts", mask_texts)
    monkeypatch.setattr(hit_documents, "content_source_states", source_states)
    got, coverage = await stack_knowledge.content_collect(
        "acme", "docs", "agent-1", "the plan", 2, plan, frozenset()
    )
    assert [(h.namespace, h.source_uri) for h in got.hits] == [
        ("docs", "doc://a"),
        (mirror, "doc://b"),
    ]
    assert got.proofs is None and coverage == []
    assert asked[0]["namespaces"] == ["docs", mirror]
    assert asked[0]["mirrors"] == {mirror: plan}
    assert asked[0]["vector_only"] is True and asked[0]["lexical_weight"] == 0.0
    plan.marked = False
    await stack_knowledge.content_collect("acme", "docs", "agent-1", "x", 2, plan, frozenset())
    assert asked[-1]["namespaces"] == ["docs"] and asked[-1]["mirrors"] == {}
