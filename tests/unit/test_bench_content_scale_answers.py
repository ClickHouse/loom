"""bench/content_scale_answers.py with no server or provider: the search, the training, the
directory and the embedder are fakes, and the windows' read runs on clickhouse-local."""

from __future__ import annotations

import contextlib
import dataclasses
import json
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import beir_knowledge as beir
from bench import content_scale_answers as answers
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench.knowledge_retrieval import digest
from server.core import content_directory
from server.core.schema import content_migrate
from server.embedding import content as content_embedding
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import content_search
from server.llm.embedding_route import Reads
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


def _per_query(n: int, delta: float = 0.0) -> tuple[dict[str, float], dict[str, float]]:
    today = {f"q{i}": (i % 10) / 10 for i in range(n)}
    return {q: v + delta for q, v in today.items()}, today


def test_the_section_is_what_the_answers_gate_reads_and_judges() -> None:
    shard, today = _per_query(gates.ANSWER_QUERIES)
    short_shard, short_today = _per_query(gates.ANSWER_QUERIES - 1)
    worse, _ = _per_query(gates.ANSWER_QUERIES, delta=-0.05)
    section: dict[str, Any] = {"instrument": {"page": answers.PAGE}}
    for way in gates.ANSWER_WAYS:
        section[way] = {"scifact": answers.compared(shard, today)}

    result = gates.answers({"answers": section}, gates.Model())

    assert result.verdict == "pass"
    assert [c.name for c in result.checks] == [f"{w}: scifact" for w in gates.ANSWER_WAYS]
    section[answers.LISTS]["nfcorpus"] = answers.compared(short_shard, short_today)
    section[answers.EXHAUSTIVE]["arguana"] = answers.compared(worse, today)
    found = {c.name: c for c in gates.answers({"answers": section}, gates.Model()).checks}
    assert found[f"{answers.LISTS}: nfcorpus"].verdict == "fail"
    assert found[f"{answers.LISTS}: nfcorpus"].detail.startswith("unresolved")
    assert found[f"{answers.EXHAUSTIVE}: arguana"].verdict == "fail"
    assert "-5.00 points" in found[f"{answers.EXHAUSTIVE}: arguana"].detail


def test_identical_runs_compare_at_zero_with_no_width() -> None:
    shard, today = _per_query(40)

    row = answers.compared(shard, today)

    assert (row["mean"], row["lower"], row["upper"]) == (0.0, 0.0, 0.0)
    assert row["queries"] == 40
    assert row["wins_losses_ties"] == [0, 0, 40]
    assert row["shard_ndcg@10"] == row["today_ndcg@10"]


def test_a_known_per_query_delta_gives_its_mean_in_points() -> None:
    shard, today = _per_query(30, delta=0.05)
    row = answers.compared(shard, today)
    assert row["mean"] == pytest.approx(5.0)
    assert row["lower"] == pytest.approx(5.0) and row["upper"] == pytest.approx(5.0)

    today = {"a": 0.5, "b": 0.5, "c": 0.5, "d": 0.5}
    shard = {"a": 0.6, "b": 0.48, "c": 0.5, "d": 0.54}
    row = answers.compared(shard, today)
    assert row["mean"] == pytest.approx(3.0)
    assert row["lower"] < row["mean"] < row["upper"]
    assert row["wins_losses_ties"] == [2, 1, 1]
    assert answers.compared(shard, today) == row  # a fixed seed


def _set() -> answers.BeirSet:
    return answers.BeirSet(
        name="toy",
        namespace="beir-toy",
        documents=frozenset({"beir:d0", "beir:d1"}),
        queries={"q1": "first query", "d1": "second query"},
        qrels={"q1": {"d1": 2, "d0": 0}, "d1": {"d0": 1}},
        today={"q1": 0.0, "d1": 1.0},
        instrument={"corpus": "beir:tag", "chunks": 2},
    )


def _placed() -> answers.Placed:
    def entry(namespace: str, shard: int) -> Any:
        return SimpleNamespace(namespace=namespace, shard_ids=lambda: (shard,))

    return answers.Placed(
        uris=["beir:d0", "beir:d1"],
        exhaustive=entry("toy-x", 1),
        lists=[entry(f"toy-l{i:02d}", 2 + i) for i in range(answers.SLICES)],
        vectors={"first query": [1.0, 0.0], "second query": [0.0, 1.0]},
    )


async def test_each_answer_asks_the_page_lexical_weight_and_depth_of_knowledge_search(
    monkeypatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def search(org, namespaces, query, principals, **kw) -> Any:
        reads = Reads.of(org, namespaces)
        vector = await content_embedding.documents_vector(query, "prefix:2:m", reads=reads)
        asked.append(
            {
                "org": org,
                "namespaces": namespaces,
                "query": query,
                "vector": vector,
                "principals": principals,
                "depth": settings.knowledge_content_fusion_depth,
                **kw,
            }
        )
        # Both documents, d1's twice: a document scores once, and a query's own id never.
        found = ["ladder://doc/1", "ladder://doc/1", "ladder://doc/0"]
        hits = [SimpleNamespace(source_uri=u) for u in found]
        # A page short loses no part; the first query's deadline cut does.
        coverage = [SimpleNamespace(state="partial", reason=content_search.PAGE_SHORT)]
        if len(asked) == 1:
            coverage.append(SimpleNamespace(state="partial", reason="deadline"))
        return SimpleNamespace(hits=hits, coverage=coverage, shards=2, answered=1)

    monkeypatch.setattr(content_search, "search", search)
    depth = settings.knowledge_content_fusion_depth

    found = await answers.searched(_set(), _placed(), ["toy-x"])

    assert [a["limit"] for a in asked] == [beir.DEPTH, beir.DEPTH]
    want_weight = KnowledgeSearchInput.model_fields["lexical_weight"].default
    assert [a["lexical_weight"] for a in asked] == [want_weight, want_weight]
    assert [a["depth"] for a in asked] == [300, 300]  # three times the page, as main fuses
    assert [a["vector"] for a in asked] == [[1.0, 0.0], [0.0, 1.0]]
    assert {a["org"] for a in asked} == {load.ANSWERS_ORG}
    assert asked[0]["principals"] == load.reader([])
    assert settings.knowledge_content_fusion_depth == depth
    assert found["ndcg"]["q1"] == pytest.approx(
        beir.score(["d1", "d0"], {"d1": 2, "d0": 0})["ndcg@10"]
    )
    assert found["ndcg"]["d1"] == 1.0  # d1's own passage dropped: d0 first
    assert (found["partial"], found["shards_short"]) == ({"deadline": 1}, 2)


async def test_each_way_runs_only_when_its_namespaces_are_read_as_it_names(
    monkeypatch,
) -> None:
    ran: list[tuple[list[str], int]] = []
    read = {"exhaustive": {"exhaustive"}, "lists": {"lists"}}

    async def paths(entries, wait_s) -> set[str]:
        return read["lists" if settings.content_exhaustive_rows == 0 else "exhaustive"]

    async def searched(s, p, namespaces) -> dict[str, Any]:
        ran.append((list(namespaces), settings.content_exhaustive_rows))
        return {"ndcg": dict(s.today), "partial": {}, "shards_short": 0}

    monkeypatch.setattr(answers, "paths", paths)
    monkeypatch.setattr(answers, "searched", searched)
    catalog = settings.content_exhaustive_rows

    rows = await answers.answered(_set(), _placed(), 60.0)

    assert ran == [
        (["toy-x"], catalog),
        ([f"toy-l{i:02d}" for i in range(answers.SLICES)], 0),
    ]
    assert list(rows) == list(gates.ANSWER_WAYS)
    assert rows[answers.LISTS]["per_query"] == {"q1": 0.0, "d1": 1.0}
    assert rows[answers.LISTS]["lower"] == 0.0
    read["lists"] = {"lists", "exhaustive"}  # a slice too small for lists
    with pytest.raises(SystemExit, match="not lists"):
        await answers.answered(_set(), _placed(), 60.0)
    assert settings.content_exhaustive_rows == catalog


def _dataset(root: Path) -> Path:
    data = root / "toy"
    (data / "qrels").mkdir(parents=True)
    rows = [{"_id": "d0", "title": "A", "text": "one"}, {"_id": "d1", "title": "", "text": "two"}]
    (data / "corpus.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    query = {"_id": "q1", "text": "what  is\n two"}
    (data / "queries.jsonl").write_text(json.dumps(query) + "\n")
    (data / "qrels" / "test.tsv").write_text("query-id\tcorpus-id\tscore\nq1\td1\t1\n")
    return data


def _report(
    root: Path, data: Path, params: dict[str, Any] | None = None, **instrument: Any
) -> Path:
    """Today's report of the set in `data`, with `params` and the `instrument` fields given
    in place of its own."""
    docs, queries, qrels = beir.load(data)
    report = {
        "instrument": {
            "op": "knowledge.search",
            "embedding_model": "m",
            "corpus": beir.corpus_tag(docs, "m"),
            "queries": digest(queries),
            "qrels": digest(qrels),
            **instrument,
        },
        "params": {"rerank": "none"} if params is None else params,
        "queries": [{"id": "q1", "cluster": "q1", "metrics": {"ndcg@10": 0.25}}],
    }
    path = root / "report.json"
    path.write_text(json.dumps(report))
    return path


def test_todays_report_must_have_searched_the_same_set_at_the_ops_defaults(tmp_path) -> None:
    data = _dataset(tmp_path)

    s = answers.read_set("toy", _report(tmp_path, data), tmp_path)

    assert s.namespace == "beir-toy"
    assert s.documents == {"beir:d0", "beir:d1"}
    assert s.queries == {"q1": "what is two"}  # as a search embeds it
    assert s.today == {"q1": 0.25}
    for arm in ({"rerank": "cohere"}, {"rerank": "none", "lexical_weight": 1.0}):
        with pytest.raises(SystemExit, match="op's defaults"):
            answers.read_set("toy", _report(tmp_path, data, params=arm), tmp_path)
    with pytest.raises(SystemExit, match="op's defaults"):
        answers.read_set("toy", _report(tmp_path, data, op="search.query"), tmp_path)
    for field in ("corpus", "queries", "qrels"):
        with pytest.raises(SystemExit, match="another corpus"):
            answers.read_set("toy", _report(tmp_path, data, **{field: "other"}), tmp_path)


def test_todays_windows_keep_their_texts_contexts_and_vectors() -> None:
    windows = [
        {"source_uri": "beir:a", "chunk_idx": 0, "content": "a0", "context": "Title A"},
        {"source_uri": "beir:a", "chunk_idx": 1, "content": "a1", "context": "Title A"},
        {"source_uri": "beir:b", "chunk_idx": 0, "content": "b0", "context": ""},
    ]
    vectors = np.eye(3, dtype=np.float32)

    uris, docs = answers.documents(windows, vectors)

    assert uris == ["beir:a", "beir:b"]
    assert [d.index for d in docs] == [0, 1]
    assert [d.texts for d in docs] == [("a0", "a1"), ("b0",)]
    assert [d.contexts for d in docs] == [("Title A", "Title A"), ("",)]
    assert np.array_equal(docs[0].vectors, vectors[:2])
    assert np.array_equal(docs[1].vectors, vectors[2:])
    group = load.access_group(_entry(), None)
    assert load.entry_of(docs[0], group).contexts == ("Title A", "Title A")
    assert load.document_of(docs[1].uri) == 1


def _entry() -> Any:
    return content_directory.Entry(
        org=load.ANSWERS_ORG,
        namespace="toy-x",
        org_id=7,
        ns_id=11,
        shards=(content_directory.ShardRange(0, 0, 3),),
        state="live",
        generation=1,
        writer_buckets=1,
        models=("prefix:2:m",),
    )


class Embedder:
    """Vectors of a text's length, a query's apart from a document's."""

    model_name = "m"
    dim = 3

    def __init__(self) -> None:
        self.documents: list[list[str]] = []
        self.queries: list[str] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.documents.append(list(texts))
        return [[float(len(t)), 1.0, 9.0] for t in texts]

    async def embed(self, text: str) -> list[float]:
        self.queries.append(text)
        return [1.0, float(len(text)), 9.0]


async def test_a_vector_is_embedded_once_by_kind_model_and_text(tmp_path) -> None:
    embedder = Embedder()
    store = answers.Vectors(tmp_path / "vectors.sqlite")
    try:
        got = await store.prefix(embedder, "document", ["ab", "abcd", "ab"], 2)
        again = await store.prefix(embedder, "document", ["abcd", "ab"], 2)
        asked = await store.prefix(embedder, "query", ["ab"], 2)
        embedder.model_name = "other"
        await store.prefix(embedder, "query", ["ab"], 2)
    finally:
        store.close()

    assert embedder.documents == [["ab", "abcd"]]  # each text once, and none on a rerun
    assert embedder.queries == ["ab", "ab"]  # another kind, then another model
    want = np.array([[2, 1], [4, 1], [2, 1]], dtype=np.float32)
    want /= np.linalg.norm(want, axis=1, keepdims=True)
    assert np.allclose(got, want)
    assert np.allclose(again, want[[1, 0]])
    assert np.allclose(asked, np.array([[1, 2]]) / np.sqrt(5))
    reopened = answers.Vectors(tmp_path / "vectors.sqlite")
    try:
        embedder.model_name = "m"
        await reopened.prefix(embedder, "document", ["ab"], 3)
    finally:
        reopened.close()
    assert embedder.documents == [["ab", "abcd"]]  # kept across processes, at any width


def _chunk(
    uri: str, idx: int, content: str, *, version: int = 1, model: str = "m", erased: str = "NULL"
) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "tags, embedding_model, doc_version, doc_superseded_at) VALUES ('bench', 'beir-toy', "
        f"'{uri}', {idx}, '{content}', 'Title', ['beir:tag'], '{model}', {version}, {erased})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_windows_read_are_the_live_ones_under_the_searchs_label() -> None:
    cell = LocalCH(
        ddl("chunks"),
        ddl("chunk_supersessions"),
        # d0 replaced by a version of fewer windows: the retired one's rows stay in place.
        *(_chunk("beir:d0", i, f"old{i}") for i in range(3)),
        *(_chunk("beir:d0", i, f"new{i}", version=2) for i in range(2)),
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        "doc_version, superseded_at) VALUES ('bench', 'beir-toy', 'm', 'beir:d0', 1, now())",
        # d1 under the search's label and under another one, as after a rebuild.
        _chunk("beir:d1", 0, "d1"),
        _chunk("beir:d1", 0, "d1 of another model", model="other"),
        _chunk("beir:d1", 1, "erased", erased="now()"),
    )
    s = dataclasses.replace(_set(), instrument={"corpus": "beir:tag", "chunks": 3})

    windows = await answers.windows_of(s, cell, "bench", "m")

    assert [(w["source_uri"], w["content"]) for w in windows] == [
        ("beir:d0", "new0"),
        ("beir:d0", "new1"),
        ("beir:d1", "d1"),
    ]
    assert all(w["context"] == "Title" for w in windows)


class _Cell:
    """A cell that returns `windows` for the windows' read."""

    def __init__(self, windows: list[dict[str, Any]]) -> None:
        self.windows = windows
        self.asked: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert sql == answers._WINDOWS
        self.asked.append(params)
        return self.windows


def _windows(documents: int) -> list[dict[str, Any]]:
    """Windows of `documents` documents, one or two each, in document and chunk order."""
    return [
        {
            "source_uri": f"beir:d{d:02d}",
            "content": f"text {d}.{c}",
            "context": f"Title {d}",
            "tagged": 1,
        }
        for d in range(documents)
        for c in range(1 + d % 2)
    ]


def _toy(documents: int) -> answers.BeirSet:
    windows = _windows(documents)
    return answers.BeirSet(
        name="toy",
        namespace="beir-toy",
        documents=frozenset(w["source_uri"] for w in windows),
        queries={"q1": "first query"},
        qrels={"q1": {"d01": 1}},
        today={"q1": 0.5},
        instrument={"corpus": "beir:tag", "chunks": len(windows)},
    )


async def test_windows_other_than_the_ones_the_report_searched_are_refused() -> None:
    s = _toy(3)
    windows = _windows(3)
    cell = _Cell(windows)

    assert await answers.windows_of(s, cell, "bench", "m") == windows
    assert cell.asked == [
        {"org": "bench", "namespace": "beir-toy", "em": "m", "corpus": "beir:tag"}
    ]
    extra = [*windows, {**windows[0], "source_uri": "beir:other"}]
    other_corpus = [*windows[:-1], {**windows[-1], "tagged": 0}]
    for found, why in (
        (windows[1:], "1 documents missing"),
        (extra, "1 extra"),
        (other_corpus, "1 windows of another corpus or model"),
        (windows[:-1], "where the report counted 4"),  # other chunk settings
    ):
        with pytest.raises(SystemExit, match=why):
            await answers.windows_of(s, _Cell(found), "bench", "m")


def _placed_entry(shard: int, namespace: str, ns_id: int) -> content_directory.Entry:
    return content_directory.Entry(
        org=load.ANSWERS_ORG,
        namespace=namespace,
        org_id=7,
        ns_id=ns_id,
        shards=(content_directory.ShardRange(0, 0, shard),),
        state="live",
        generation=1,
        writer_buckets=1,
        models=("prefix:2:m",),
    )


def _training_settings() -> tuple[Any, ...]:
    return (
        settings.content_exhaustive_rows,
        settings.content_list_rows,
        settings.content_retrain_growth,
        settings.content_writer_idle_release_seconds,
    )


async def test_each_document_is_written_once_to_each_way_the_lists_trained_first(
    monkeypatch, tmp_path
) -> None:
    inside = {"writing": False}
    placed: dict[str, content_directory.Entry] = {}
    writes: list[tuple[str, list[int], Any, tuple[Any, ...], bool]] = []
    waited: list[tuple[list[str], tuple[Any, ...], bool, int]] = []

    @contextlib.asynccontextmanager
    async def writing() -> Any:
        inside["writing"] = True
        try:
            yield
        finally:
            inside["writing"] = False

    async def place(shard, namespaces, org) -> dict[str, content_directory.Entry]:
        [ns] = namespaces
        assert org == load.ANSWERS_ORG
        placed[ns] = _placed_entry(shard, ns, len(placed) + 1)
        return {ns: placed[ns]}

    async def write_batch(entry, docs, layout) -> Any:
        at = _training_settings()
        writes.append((entry.namespace, [d.index for d in docs], layout, at, inside["writing"]))
        return SimpleNamespace(refused=0, vectors_dropped=0)

    async def paths(entries, wait_s) -> set[str]:
        names = [e.namespace for e in entries]
        waited.append((names, _training_settings(), inside["writing"], len(writes)))
        return {"lists"}

    monkeypatch.setattr(load, "writing", writing)
    monkeypatch.setattr(load, "place", place)
    monkeypatch.setattr(load, "write_batch", write_batch)
    monkeypatch.setattr(answers, "paths", paths)
    catalog = _training_settings()
    documents = 20
    embedder = Embedder()
    store = answers.Vectors(tmp_path / "vectors.sqlite")
    cell = _Cell(_windows(documents))
    args = SimpleNamespace(org="bench", run="r1", batch=3, in_flight=2, training_wait=60.0)
    try:
        found = await answers.write_sets([_toy(documents)], cell, store, embedder, range(17), args)
    finally:
        store.close()

    p = found["toy"]
    lists = [f"toy-r1-l{k:02d}" for k in range(answers.SLICES)]
    assert p.uris == sorted(_toy(documents).documents)
    assert (p.exhaustive.namespace, p.exhaustive.shard_ids()) == ("toy-r1-x", (0,))
    assert [(e.namespace, e.shard_ids()) for e in p.lists] == [
        (ns, (k + 1,)) for k, ns in enumerate(lists)
    ]
    assert list(p.vectors) == ["first query"]
    by_namespace: dict[str, list[int]] = defaultdict(list)
    for ns, indices, *_ in writes:
        by_namespace[ns] += indices
    assert sorted(by_namespace["toy-r1-x"]) == list(range(documents))
    for k, ns in enumerate(lists):
        assert by_namespace[ns] == list(range(k, documents, answers.SLICES))
    # Every slice written and trained under training(), then the exhaustive way at the
    # catalog's threshold, all inside the writer's leases.
    [(names, at, waited_inside, before)] = waited
    assert names == lists
    training = (0, answers.LIST_ROWS, hosted.AT_ITS_ROWS, hosted.HOLD_S)
    assert at == training and waited_inside
    assert {w[0] for w in writes[:before]} == set(lists)
    assert {w[0] for w in writes[before:]} == {"toy-r1-x"}
    assert {w[3] for w in writes[:before]} == {training}
    assert {w[3] for w in writes[before:]} == {catalog}
    assert all(w[2] is answers.NAMESPACE_WIDE and w[4] for w in writes)
    assert _training_settings() == catalog
    # The windows read and embedded once, for both ways.
    assert (len(cell.asked), len(embedder.documents)) == (1, 1)
    assert embedder.queries == ["first query"]


async def test_a_stack_is_registered_once_per_database_and_refused_under_other_services(
    monkeypatch,
) -> None:
    warehouses: dict[str, content_directory.Warehouse] = {}
    shards: dict[int, content_directory.Shard] = {}
    migrated: list[int] = []

    async def registry() -> Any:
        return SimpleNamespace(shards=dict(shards), warehouses=dict(warehouses))

    @contextlib.asynccontextmanager
    async def writing() -> Any:
        yield "w"

    async def register_warehouse(w, name, writer, search) -> None:
        warehouses[name] = content_directory.Warehouse(name, writer, search)

    async def register_shard(w, kind, org, warehouse, database, target_bytes) -> int:
        shard = 100 + len(shards)
        row = content_directory.Shard(shard, kind, org, warehouse, database, "live", target_bytes)
        shards[shard] = row
        return shard

    async def apply_shard(shard) -> None:
        migrated.append(shard)

    async def refuse_shared() -> None:
        pass

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "register_warehouse", register_warehouse)
    monkeypatch.setattr(content_directory, "register_shard", register_shard)
    monkeypatch.setattr(content_migrate, "apply_shard", apply_shard)
    monkeypatch.setattr(load, "refuse_shared", refuse_shared)
    stack = load.Stack("w:1", "s:1", "db", 1 << 40)

    first = await answers.stack(stack)
    again = await answers.stack(stack)

    assert first == again == list(range(100, 117))
    assert [shards[s].database for s in first] == [f"db_{i}" for i in range(17)]
    assert list(warehouses) == [answers.WAREHOUSE] and len(shards) == 17
    assert migrated == first + first
    for other, why in (
        (load.Stack("w:2", "s:1", "db", 1 << 40), "not w:2 and s:1"),
        (load.Stack("w:1", "s:2", "db", 1 << 40), "not w:1 and s:2"),
        (load.Stack("w:1", "s:1", "db", 1 << 30), f"not {1 << 30}"),
    ):
        with pytest.raises(SystemExit, match=why):
            await answers.stack(other)
    assert len(shards) == 17
    # Another database is a stack of its own on the same services, at its own target size.
    beside = await answers.stack(load.Stack("w:1", "s:1", "db2", 1 << 30))
    assert beside == list(range(117, 134))
    assert [(shards[s].database, shards[s].target_bytes) for s in beside] == [
        (f"db2_{i}", 1 << 30) for i in range(17)
    ]
    assert await answers.stack(stack) == first
    with pytest.raises(SystemExit, match=f"not {1 << 30}"):
        await answers.stack(load.Stack("w:1", "s:1", "db", 1 << 30))
    with pytest.raises(SystemExit, match=f"not {1 << 40}"):
        await answers.stack(load.Stack("w:1", "s:1", "db2", 1 << 40))
    with pytest.raises(SystemExit, match="not w:2 and s:1"):
        await answers.stack(load.Stack("w:2", "s:1", "db3", 1 << 40))
    assert len(shards) == 34


async def test_a_set_named_twice_is_refused_before_anything_is_read(monkeypatch, tmp_path) -> None:
    def read_set(name, report, data_dir) -> Any:
        raise AssertionError(f"{name} was read")

    monkeypatch.setattr(answers, "read_set", read_set)
    monkeypatch.setattr(answers.pg, "enabled", lambda: True)
    named = ["scifact=a.json", "nfcorpus=b.json", "scifact=c.json", "nfcorpus=d.json"]
    argv = [a for n in named for a in ("--set", n)] + ["--out", str(tmp_path / "out.json")]

    with pytest.raises(SystemExit, match="^--set names each set once: scifact, nfcorpus$"):
        await answers.run(answers.parser().parse_args(argv))
