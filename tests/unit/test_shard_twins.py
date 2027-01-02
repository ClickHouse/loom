"""The shard twins of main's joined, term and stack reads
(server/knowledge/store/shard_{tables,terms,turns,parses,links}.py and
`stack_knowledge.content_collect`). On clickhouse-local: a per-document row is read beside
its document's newest landed live head (a deleted one's too, when asked) at a version whose
newest head row serves it and holds a key, so an erased or taken-back version's row is never
returned; the ranking keeps a posting only at its document's newest live version and scores
it as main's does; the term counts sum a namespace's unmerged slices; the postings report
counts 0 for a namespace that holds nothing and leaves out a chunk row with no term; the
change mark moves with every landed head row; every statement keeps only the key range a
shard owns of a spread namespace. An import scan finds no op, worker, boot step or CLI
command reaching the twins. On fakes: the stack's marked read searches the namespace and its
plan's mirrors by the vector leg alone and chooses its hits as `collect` does.
tests/integration/test_shard_twins_pg.py compares each twin with main's read after a
cutover."""

from __future__ import annotations

import ast
import re
from collections.abc import Collection
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import bm25
from server.knowledge.app import content_hit_documents, field_masking
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import content_batch
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain.content_seal import DocumentKey, doc_address
from server.knowledge.store import (
    shard_links,
    shard_reads,
    shard_tables,
    shard_terms,
    shard_turns,
)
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
    under a withdrawn 105; 5 live at 106, its version 60 taken back, which keeps its key."""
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
            _version(5, 60, 1),
            _version(5, 60, 2, "taken_back"),
            _version(5, 106, 3),
        ],
    )


async def _run(
    shard: TwinShard,
    sql: str,
    params: dict[str, Any],
    owned: dict[int, tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    """`sql`'s rows on `shard`, the key range term of the namespaces of `owned` in place as
    `shard_tables.read` puts it."""
    bound = {"org_id": ORG, "ns": [NS], **params}
    data = shard_tables.owned_sql(sql, bound, owned or {})
    return (await shard_reads.run(shard, shard_reads.placed(data), bound, {})).rows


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


async def _joined(
    shard: TwinShard, *, deleted: bool = False, owned: dict[int, tuple[int, int]] | None = None
) -> list[str]:
    sql = shard_tables.joined_sql("discussion_turns", ("source_uri", "revision"), deleted=deleted)
    return sorted(str(r["source_uri"]) for r in await _run(shard, sql, {}, owned))


@needs_ch
async def test_a_row_is_read_beside_a_live_head_at_a_version_that_holds_a_key(
    shard: TwinShard,
) -> None:
    _heads(shard)
    turns = [_turn(1, 101), _turn(2, 102), _turn(3, 50), _turn(4, 104), _turn(5, 60)]
    shard.insert("discussion_turns", turns)
    # Document 5's row is of the version taken back, which its live head does not serve.
    assert await _joined(shard) == ["doc://1", "doc://4"]
    assert await _joined(shard, deleted=True) == ["doc://1", "doc://2", "doc://4"]
    shard.insert("discussion_turns", [_turn(5, 106)])
    assert await _joined(shard) == ["doc://1", "doc://4", "doc://5"]
    # A spread namespace's shard reads the documents of its key range alone.
    assert await _joined(shard, owned={NS: (4, 9)}) == ["doc://4", "doc://5"]


@needs_ch
async def test_a_joined_read_keeps_rows_by_their_head_orders_and_cuts_them(
    shard: TwinShard,
) -> None:
    _heads(shard)
    # The heads are at revision 0; document 1's row is of revision 2.
    at_head = [{**_turn(n, cv), "revision": 0} for n, cv in ((4, 104), (5, 106), (3, 103))]
    shard.insert("discussion_turns", [{**_turn(1, 101), "revision": 2}, *at_head])
    sql = shard_tables.joined_sql(
        "discussion_turns",
        ("source_uri", "revision"),
        where=" AND source_uri > {after:String}",
        matched=" AND t.revision = h.revision",
        tail="ORDER BY t.source_uri LIMIT {limit:UInt32}",
    )
    rows = await _run(shard, sql, {"after": "doc://1", "limit": 2})
    assert [str(r["source_uri"]) for r in rows] == ["doc://3", "doc://4"]
    rows = await _run(shard, sql, {"after": "", "limit": 9})
    assert [str(r["source_uri"]) for r in rows] == ["doc://3", "doc://4", "doc://5"]


@needs_ch
async def test_live_heads_are_read_by_address(shard: TwinShard) -> None:
    uris = ["doc://a", "doc://b", "doc://c"]
    shard.insert(
        "heads",
        [_head(i, doc_key=doc_address(uri), source_uri=uri) for i, uri in enumerate(uris, 1)],
    )
    params: dict[str, Any] = {}
    keys = shard_tables.addressed(params, ["doc://c", "doc://a", "doc://none"])
    rows = await _run(shard, shard_tables.live_heads_sql(keys=keys), params)
    assert sorted(str(r["source_uri"]) for r in rows) == ["doc://a", "doc://c"]


@needs_ch
async def test_live_heads_keep_a_spread_namespaces_key_range(shard: TwinShard) -> None:
    _heads(shard)
    rows = await _run(shard, shard_tables.live_heads_sql(), {}, {NS: (2, 4)})
    assert sorted(str(r["source_uri"]) for r in rows) == ["doc://3", "doc://4"]


def _posting(n: int, cv: int, count: int) -> dict[str, Any]:
    return postings.Posting(ORG, NS, ALPHA, 0, n, cv, 0, count, 12, 1, 0, 0)._asdict()


_RANKED = {"terms": [ALPHA], "r_t0": ALPHA, "idfs": [1.5], "avgdl": 10.0, "window": 10}


@needs_ch
async def test_the_ranking_keeps_a_posting_only_at_its_documents_newest_live_version(
    shard: TwinShard,
) -> None:
    _heads(shard)
    shard.insert(
        "postings",
        [_posting(1, 101, 2), _posting(2, 102, 1), _posting(3, 50, 3), _posting(4, 104, 1)],
    )
    sql = shard_terms.ranked_sql(1, shared_only=False, include_hidden=False)
    found = [(str(r["source_uri"]), float(r["lexical"])) for r in await _run(shard, sql, _RANKED)]
    assert [uri for uri, _ in found] == ["doc://1", "doc://4"]
    for (_, score), tf in zip(found, (2, 1), strict=True):
        assert score == pytest.approx(bm25.term(tf, 1.5, dl=12, avgdl=10.0), rel=1e-6)
    # A spread namespace's shard ranks the postings of its key range alone.
    rows = await _run(shard, sql, _RANKED, {NS: (3, 9)})
    assert [str(r["source_uri"]) for r in rows] == ["doc://4"]


def _vector(n: int, cv: int, chunk: int, model: str) -> dict[str, Any]:
    return {
        "org_id": ORG,
        "ns_id": NS,
        "doc_key": _key(n),
        "content_version": cv,
        "chunk": chunk,
        "model": model,
        "vector": [1],
        "scale": 1.0,
    }


@needs_ch
async def test_the_postings_report_counts_the_live_versions_of_the_key_range(
    shard: TwinShard,
) -> None:
    served = "prefix:1024:m"
    params = {"served": [(NS, served)]}
    # No head: both counts read 0, not NULL.
    assert [
        (int(r["chunk_rows"]), int(r["rankable_chunks"]))
        for r in await _run(shard, shard_terms.REPORT_SQL, params)
    ] == [(0, 0)]
    _heads(shard)

    def terms(n: int, cv: int, chunk: int) -> dict[str, Any]:
        return {
            "org_id": ORG,
            "ns_id": NS,
            "doc_key": _key(n),
            "content_version": cv,
            "chunk": chunk,
            "terms": [ALPHA],
            "tfs": [1],
            "chunk_length": 12,
        }

    # Document 2 is deleted and 3's version 50 erased: their rows are not counted. Nor is
    # the row a keyed chunk with no term keeps, which the cell's table does not hold.
    keyed = {**terms(1, 101, 2), "terms": [], "tfs": [], "chunk_length": 0, "keys": ["h"]}
    shard.insert(
        "chunk_terms",
        [
            terms(1, 101, 0),
            terms(1, 101, 1),
            keyed,
            terms(2, 102, 0),
            terms(3, 50, 0),
            terms(4, 104, 0),
        ],
    )
    shard.insert(
        "vectors",
        [
            _vector(1, 101, 0, served),
            _vector(1, 101, 0, served),
            _vector(1, 101, 1, "other"),
            _vector(2, 102, 0, served),
            _vector(4, 104, 0, served),
        ],
    )
    rows = await _run(shard, shard_terms.REPORT_SQL, params)
    assert [(int(r["chunk_rows"]), int(r["rankable_chunks"])) for r in rows] == [(3, 2)]
    rows = await _run(shard, shard_terms.REPORT_SQL, params, {NS: (3, 9)})
    assert [(int(r["chunk_rows"]), int(r["rankable_chunks"])) for r in rows] == [(1, 1)]


@needs_ch
async def test_the_change_mark_moves_with_every_landed_head_row(shard: TwinShard) -> None:
    tag = "source:wiki"

    async def mark(owned: dict[int, tuple[int, int]] | None = None) -> tuple[int, int]:
        [row] = await _run(shard, shard_turns.CHANGES_SQL, {"tag": tag}, owned)
        return int(row["n"]), int(row["hashes"])

    at = "2027-01-02 03:04:05.678"
    shard.insert("heads", [{**_version(1, 101, 1), "tags": [tag], "ins_time": at}])
    first = await mark()
    # Landed in the same millisecond, on a clock behind: the mark still moves.
    shard.insert("heads", [{**_version(1, 101, 2), "tags": [tag], "ins_time": at}])
    second = await mark()
    shard.insert(
        "heads", [{**_version(4, 104, 1), "tags": [tag], "ins_time": "2020-01-01 00:00:00.000"}]
    )
    assert len({first, second, await mark()}) == 3
    assert (await mark({NS: (4, 9)}))[0] == 1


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


_TWINS = (
    "shard_anchors",
    "shard_tables",
    "shard_terms",
    "shard_turns",
    "shard_parses",
    "shard_links",
    "shard_marks",
    "shard_facets",
    "shard_items",
)
_NAMES = ("content_collect", "content_source_states")


def _imported_twins(tree: ast.AST) -> set[str]:
    """The twin modules `tree` imports, by any spelling: `import ...store.<twin>`, `from
    ...store import <twin>` (in parentheses across lines too) or `from ...store.<twin>
    import ...`."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
        else:
            continue
        found |= {t for t in _TWINS for n in names if n == f"server.knowledge.store.{t}"}
    return found


def test_the_import_scan_reads_every_spelling() -> None:
    text = (
        "from server.knowledge.store import (\n    documents,\n    shard_terms,\n)\n"
        "import server.knowledge.store.shard_links\n"
        "from server.knowledge.store.shard_turns import linked_keys\n"
    )
    assert _imported_twins(ast.parse(text)) == {"shard_terms", "shard_links", "shard_turns"}


def test_no_op_worker_boot_step_or_cli_command_reaches_the_twins() -> None:
    """The twins are imported by each other alone, and the stack's twin and its source
    states are named only where they are defined and where the one calls the other: the
    content tier's switch routes main's callers to them."""
    twin_files = {f"server/knowledge/store/{name}.py" for name in _TWINS}
    importers: dict[str, set[str]] = {}
    named: dict[str, set[str]] = {}
    for path in (ROOT / "server").rglob("*.py"):
        where = str(path.relative_to(ROOT))
        tree = ast.parse(path.read_text())
        for name in _imported_twins(tree):
            importers.setdefault(name, set()).add(where)
        words = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Name):
                words.add(n.id)
            elif isinstance(n, ast.Attribute):
                words.add(n.attr)
            elif isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef):
                words.add(n.name)
        for name in _NAMES:
            if name in words:
                named.setdefault(name, set()).add(where)
    outside = {name: found - twin_files for name, found in importers.items() if found - twin_files}
    # The list's twin opens a deleted head's sealed row and reads a property's records.
    assert outside == {
        "shard_tables": {
            "server/knowledge/app/content_hit_documents.py",
            "server/knowledge/app/shard_reads.py",
        },
        "shard_parses": {"server/knowledge/app/shard_reads.py"},
    }
    assert named == {
        "content_collect": {"server/memory/app/stack_knowledge.py"},
        "content_source_states": {
            "server/knowledge/app/content_hit_documents.py",
            "server/memory/app/stack_knowledge.py",
        },
    }


def test_the_reverse_keys_order_an_edge_id_as_clickhouse_orders_a_uuid() -> None:
    """By its second half, then its first, as a clickhouse-local `ORDER BY` of these
    UUIDs answered: main's order of a target's keys within one declaring document."""
    ids = [
        "00000000-0000-0000-0000-000000000002",
        "ff000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0100-000000000000",
        "01000000-0000-0000-0000-000000000000",
        "00000000-0000-0001-0000-000000000000",
    ]
    assert sorted(ids, key=shard_links._uuid_order) == [
        "00000000-0000-0001-0000-000000000000",
        "01000000-0000-0000-0000-000000000000",
        "ff000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        "00000000-0000-0000-0100-000000000000",
    ]


def test_a_carried_row_opens_as_it_was_sealed() -> None:
    row = {
        "doc_key": _key(1),
        "content_version": 101,
        "revision": 3,
        "recording_link_enc": "https://rec.example/1",
        "time_precision": "turn",
    }
    key = DocumentKey(bytes(32))
    sealed = content_batch.seal_carried("discussion_turns", row, key, ORG, NS)
    assert sealed["recording_link_enc"] != row["recording_link_enc"]
    opened = content_batch.open_carried("discussion_turns", sealed, key, ORG, NS)
    assert opened["recording_link"] == "https://rec.example/1"
    assert "recording_link_enc" not in opened and opened["revision"] == 3


# What the list's and search's twins take beyond PR 1's reads, each by the files that may
# name it: no op, worker, boot step or CLI command passes them until the switch does.
_FILTER_NAMES = {
    "SearchFilter": {"server/knowledge/store/content_search.py", "server/knowledge/app/content_search.py"},
    "ListPlace": {"server/knowledge/app/shard_reads.py"},
    "list_ordered_sql": {"server/knowledge/store/shard_reads.py", "server/knowledge/app/shard_reads.py"},
    "ORDER_TIMES": {"server/knowledge/store/shard_reads.py"},
    "shard_parses.records_of": {"server/knowledge/app/shard_reads.py"},
    "lexical_only=": {"server/knowledge/app/content_search.py"},
}  # fmt: skip


def _calls(module: str, function: str, keywords: Collection[str] = ()) -> set[str]:
    """The server files that call `function` of `module`, under any name they import it
    by, with any of `keywords` when given."""
    package, _, name = module.rpartition(".")
    out: set[str] = set()
    for path in (ROOT / "server").rglob("*.py"):
        tree = ast.parse(path.read_text())
        modules: set[str] = set()
        functions: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == package:
                modules |= {a.asname or a.name for a in node.names if a.name == name}
            elif isinstance(node, ast.ImportFrom) and node.module == module:
                functions |= {a.asname or a.name for a in node.names if a.name == function}
            elif isinstance(node, ast.Import):
                modules |= {a.asname for a in node.names if a.name == module and a.asname}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            called = (isinstance(f, ast.Name) and f.id in functions) or (
                isinstance(f, ast.Attribute)
                and f.attr == function
                and isinstance(f.value, ast.Name)
                and f.value.id in modules
            )
            asked = {k.arg for k in node.keywords}
            if called and (not keywords or asked & set(keywords)):
                out.add(str(path.relative_to(ROOT)))
    return out


def test_no_op_worker_boot_step_or_cli_command_passes_the_list_or_search_filters() -> None:
    named: dict[str, set[str]] = {name: set() for name in _FILTER_NAMES}
    for path in (ROOT / "server").rglob("*.py"):
        text = path.read_text()
        for name in _FILTER_NAMES:
            if re.search(rf"\b{re.escape(name)}", text):
                named[name].add(str(path.relative_to(ROOT)))
    assert named == _FILTER_NAMES
    # No server module calls the shard list, under any name, nor the shard search with
    # its filters or its lexical leg alone.
    assert _calls("server.knowledge.app.shard_reads", "list_page") == set()
    search = _calls("server.knowledge.app.content_search", "search", ("filters", "lexical_only"))
    assert search == set()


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
    monkeypatch.setattr(content_hit_documents, "content_source_states", source_states)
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
