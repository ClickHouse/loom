"""scripts/ops/vector_codes_recall.py: the probe that measures codes-first recall per read
on a cell's own data, the settings it reads under, and the census that keeps its read
list equal to the codes-first reads under server/."""

from __future__ import annotations

import ast
import asyncio
import functools
import importlib
import json
import re
from collections.abc import Callable, Collection, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from scripts.ops import vector_codes_recall as vcr
from server.core import naming, runtime_overrides, secrets_at_rest, settings_overrides
from server.core.embedding_space import fingerprint
from server.core.schema.vector_codec_ddl import CODED_BEFORE, CODED_TABLES
from server.core.vectors import code_tables
from server.core.vectors.index import access_sets, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import CHUNKS_SCOPE
from server.core.vectors.index.state import SlotValues
from server.core.vectors.search_settings import shortlist_multiplier
from server.insights.api.models_provider_setup import ProviderSetupInput
from server.insights.app import provider_runtime
from server.insights.app.provider_credentials import seal_configuration
from server.insights.domain.provider_rebuild import REBUILD_TABLES
from server.insights.domain.provider_rebuild_manifest import RebuildManifest, RebuildTablePlan
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.memory.api.models_search import MemorySearchInput
from server.memory.domain.vector_index import MEMORY_INDEX
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.test_vector_search_query_shape import _read

ROOT = Path(__file__).resolve().parents[2]
CACHE = "cache-label"


class _Result:
    def __init__(self, columns: list[str], rows: list[Any]) -> None:
        self.column_names = columns
        self.result_rows = rows


class FakeCH:
    """A raw client over a small cell: it records each statement with its parameters and
    settings, and answers each kind of statement the tool sends from the fields below."""

    def __init__(self, dim: int = 3072) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
        self.configs: list[dict[str, Any]] = []
        self.labels: list[tuple[str, int, int]] = [(CACHE, dim, 100)]
        # an install made before `chunks` was created plain still holds it coded
        coded = [*CODED_TABLES.items(), *((t, (("embedding",), None)) for t in CODED_BEFORE)]
        self.codecs = {
            (t, c): f"CODEC(Quantized('rabitq', {dim}, 0))" for t, (cols, _) in coded for c in cols
        }
        self.patches: Any = lambda: 0
        self.sets: dict[str, list[tuple[str, str, int]]] = {}
        self.state: list[dict[str, Any]] = []  # loom.memory_vector_state, newest rows
        self.mismatch: dict[str, list[tuple[Any, ...]]] = {}
        self.second: dict[str, int] = {}
        self.vectors: dict[str, list[list[float]]] = {}
        self.count: Any = lambda params: 30_000
        self.coded: Any = None  # (exact distances, params) -> coded distances
        self.exact: Any = None  # params -> exact distances

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> _Result:
        params = dict(parameters or {})
        self.calls.append((sql, params, settings))
        assert sql.lstrip().upper().startswith(("SELECT", "WITH")), sql
        if "loom.provider_configuration" in sql:
            cols = ["config_id", "parent_id", "state", "envelope", "progress", "version"]
            return _Result(cols, [tuple(r.get(c, "") for c in cols) for r in self.configs])
        if "GROUP BY model, dim" in sql:
            return _Result(["model", "dim", "n"], list(self.labels))
        if sql.startswith("SELECT key FROM loom.embedding_cache"):
            got = self.vectors.get(params["org"], [[float(i + 1)] for i in range(40)])
            return _Result(
                ["key"], [(f"{params['org']}/{i}",) for i in range(len(got))][: params["n"]]
            )
        if sql.startswith("SELECT embedding FROM loom.embedding_cache"):
            vectors = []
            for key in params["keys"]:
                org, i = key.rsplit("/", 1)
                vectors.append(self.vectors.get(org, [[float(i + 1)] for i in range(40)])[int(i)])
            return _Result(["embedding"], [(v,) for v in vectors])
        if sql.startswith("SELECT agent, user_id, session_id, memory_key"):
            if "{ids:" not in sql:  # the sample of stored rows
                return _Result(["a", "u", "s", "k"], [("a", "-", "-", f"k{i}") for i in range(40)])
            rows = [(*ident, [float(i + 1)]) for i, ident in enumerate(params["ids"])]
            return _Result(["a", "u", "s", "k", "embedding"], rows)
        if "compression_codec" in sql:
            patches = self.patches()
            rows = [(t, c, codec, patches) for (t, c), codec in self.codecs.items()]
            return _Result(["table", "name", "compression_codec", "patch_parts"], rows)
        table = re.search(r"FROM (loom\.\w+)", sql).group(1)  # type: ignore[union-attr]
        if "groupUniqArray" in sql:  # a namespace counts where none of its rows has the label
            rows = [r for r in self.mismatch.get(table, []) if params["model"] not in r[4]]
            return _Result(["org", "namespace", "served", "n", "labels"], rows)
        if "GROUP BY o, ns" in sql:
            sets = [s for s in self.sets.get(table, []) if s[2] >= params["counting"]]
            if MEMORY_INDEX.state_table in sql:
                sets = [s for s in sets if _copy_serves(self.state, table, sql, s[0], s[1])]
            if params["org"] and "{org:String}" in sql:
                sets = [s for s in sets if s[0] == params["org"]]
            return _Result(["o", "ns", "n"], sets[: params["sets"]])
        if "ORDER BY n DESC LIMIT 1" in sql:
            n = self.second.get(table)
            return _Result(["n"], [(n,)] if n is not None else [])
        if sql.startswith("SELECT count()"):
            return _Result(["count()"], [(self.count(params),)])
        assert "round(cosineDistance" in sql, sql
        limit = int(re.search(r"LIMIT (\d+)$", sql).group(1))  # type: ignore[union-attr]
        exact = self.exact(params) if self.exact else [0.1 + i / 1000 for i in range(limit)]
        if settings["vector_search_use_quantized_codes"] == 0:
            return _Result(["d"], [(d,) for d in exact])
        coded = self.coded(exact, params) if self.coded else exact
        return _Result(["d"], [(d,) for d in coded])

    def probes(self, codes: int) -> list[tuple[str, dict[str, Any], dict[str, Any] | None]]:
        return [
            c
            for c in self.calls
            if "round(cosineDistance" in c[0]
            and c[2] is not None
            and c[2]["vector_search_use_quantized_codes"] == codes
        ]


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every field the tool sets is put back after the test."""
    for name in (*provider_runtime.SERVED_FIELDS, *(r.multiplier for r in vcr.CODED_READS)):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, "embedding_provider", "")
    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-3072")
    monkeypatch.setattr(settings, "embedding_dim", 3072)
    monkeypatch.setattr(settings, "code_vector_tables", "")
    monkeypatch.setattr(settings, "code_search_vector_models", "")
    monkeypatch.setattr(settings, "code_search_vector_model_default", "")
    monkeypatch.setattr(provider_runtime, "_environment_settings", None)
    monkeypatch.setattr(runtime_overrides, "load", _snapshot({}))
    monkeypatch.setattr(
        secrets_at_rest.settings, "jwt_secret", "a-test-signing-secret-of-40-chars-x"
    )
    code_tables.reset()
    yield
    settings_overrides.reset()
    code_tables.reset()


def _snapshot(stored: dict[str, Any]) -> Any:
    async def load(*, ch: Any = None) -> runtime_overrides.Snapshot:
        return {runtime_overrides.SETTING: {(k,): v for k, v in stored.items()}} if stored else {}

    return load


def run(ch: FakeCH, *args: str, capsys: Any = None) -> tuple[int, str]:
    argv = ["--cache-model", CACHE, *args] if "--no-cache" not in args else []
    rc = vcr.main([a for a in argv if a != "--no-cache"], ch=ch)
    return rc, capsys.readouterr().out if capsys else ""


def lines(out: str) -> dict[str, dict[str, Any]]:
    return {(d := json.loads(ln))["read"]: d for ln in out.splitlines() if ln.startswith("{")}


def counting(
    ch: FakeCH, table: str = "loom.memory_embeddings", *sets: tuple[str, str, int]
) -> None:
    ch.sets[table] = list(sets) or [("o1", "n1", 30_000)]
    if table in ("loom.memory_ivf", "loom.memory_chunk_ivf"):  # the copies serve each one
        for org, ns, _ in ch.sets[table]:
            ch.state += _serving_rows(org, ns, generation="1:t")


def _serving_rows(org: str, ns: str, *, generation: str) -> list[dict[str, Any]]:
    """The state rows of a namespace whose memory method is `ivf`, both copies built,
    whose `generation` rows hold `generation`: '' for copies read as one cluster."""
    rows = [{"slot": methods.slot("method", "memory"), "value": vi.IVF, "detail": "{}"}]
    for scope in ("private", CHUNKS_SCOPE):
        of = methods.build_scope("memory", scope, vi.IVF)
        built = json.dumps({"method": vi.IVF, "reset": 0})
        rows.append(
            {"slot": methods.slot("build", "memory", of), "value": vi.READY, "detail": built}
        )
        rows.append(
            {"slot": methods.slot("generation", "memory", of), "value": generation, "detail": "{}"}
        )
    return [{"org": org, "namespace": ns, **r} for r in rows]


def _copy_serves(state: list[dict[str, Any]], table: str, sql: str, org: str, ns: str) -> bool:
    """Whether the server sends (org, ns) the copy read whose read sets `sql` counts, by its
    own reading of the namespace's state rows (`methods.method_from`, `copy_routers.centroids`)."""
    values = SlotValues.of_rows([r for r in state if (r["org"], r["namespace"]) == (org, ns)])
    scope = CHUNKS_SCOPE if table == "loom.memory_chunk_ivf" else "private"
    held = methods.method_from(values, ns, "memory", scope)
    # the conflict read, of value rows, routes by the generation's centroids alone
    routed = "leg = 'value'" in sql
    return held.serving == "ivf" and (held.generation > 0 or not routed)


# -- scoring -------------------------------------------------------------------------


def test_distance_recall_counts_by_distance_against_the_exact_rows() -> None:
    exact = [0.1 + i / 1000 for i in range(60)]
    assert vcr.distance_recall(exact, [*exact[:59], 0.9]) == 59 / 60
    last = exact[-1]
    assert vcr.distance_recall([last], [last + 1e-6]) == 1.0
    assert vcr.distance_recall([last], [last + 1e-5]) == 0.0
    # a read set smaller than the LIMIT: the denominator is the exact rows
    assert vcr.distance_recall([0.1, 0.2], [0.1, 0.2]) == 1.0
    assert vcr.distance_recall([], []) == 0.0


# -- the statements and their settings -----------------------------------------------


def test_reads_state_their_codes_setting(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    rc, _ = run(ch, "--read", "fact_leg", capsys=capsys)
    assert rc == 0
    coded, exact = ch.probes(1), ch.probes(0)
    assert len(coded) == len(exact) == vcr.PROBES
    assert coded[0][2] == {
        "vector_search_use_quantized_codes": 1,
        "vector_search_index_fetch_multiplier": 5.0,
    }
    assert exact[0][2] == {"vector_search_use_quantized_codes": 0}
    for sql, _, _ in ch.calls:
        assert "SETTINGS" not in sql
        assert "vector_search_index_fetch_multiplier" not in sql


def test_a_rejected_codes_flag_stops_the_run_without_an_exact_retry(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)

    def rejected(exact: list[float], params: dict[str, Any]) -> list[float]:
        raise RuntimeError("Code: 115. Unknown setting vector_search_use_quantized_codes")

    ch.coded = rejected
    rc, out = run(ch, "--read", "fact_leg", capsys=capsys)
    assert rc == 2 and "Unknown setting" in out
    first = next(
        i
        for i, c in enumerate(ch.calls)
        if c[2] and c[2].get("vector_search_use_quantized_codes") == 1
    )
    assert not any("cosineDistance" in c[0] for c in ch.calls[first + 1 :])


def test_each_statement_orders_by_a_bare_distance_with_final_where_the_read_resolves_versions(
    capsys: Any,
) -> None:
    ch = FakeCH()
    for read in vcr.CODED_READS:
        counting(ch, read.table_for("fake-ngram-3072"))
    run(ch, capsys=capsys)
    for read in vcr.CODED_READS:
        table = read.table_for("fake-ngram-3072")
        alias = f" AS {read.alias}" if read.alias else ""
        head = f"FROM {table}{alias}{' FINAL' if read.final else ''} WHERE {read.where()} ORDER BY "
        sent = [
            c
            for c in ch.calls
            if "round(cosineDistance" in c[0]
            and head in c[0]
            and c[0].endswith(f"LIMIT {read.limit}")
        ]
        assert sent, read.name
        col = re.escape(read.vector())
        shape = (
            rf"ORDER BY cosineDistance\({col}, \{{q:Array\(Float32\)\}}\) ASC LIMIT {read.limit}$"
        )
        assert all(re.search(shape, sql) for sql, _, _ in sent), read.name
        texts = {sql for sql, _, _ in sent}
        assert len(texts) == 1, read.name  # the exact and the coded read are one statement
        if not read.final:
            assert " FINAL" not in next(iter(texts)), read.name


def test_the_width_reads_bind_the_served_width(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    counting(ch, "loom.qa_item_embeddings")
    run(ch, capsys=capsys)
    for name in ("memory_set_peer_scan", "conflict_resolver_nearest", "tracker_embed"):
        read = next(r for r in vcr.CODED_READS if r.name == name)
        assert "embedding_dim = {dim:UInt16}" in read.read_filter
        sent = [c for c in ch.calls if read.read_filter in c[0] and "round(" in c[0]]
        assert sent and all(p["dim"] == 3072 for _, p, _ in sent), name


# -- the served configuration ------------------------------------------------------------


def _setup() -> ProviderSetupInput:
    return ProviderSetupInput.model_validate(
        {
            "llm": {"provider": "anthropic", "model": "claude-test"},
            "embedding": {
                "provider": "openai",
                "model": "text-embedding-3-small",
                "dimensions": 1536,
            },
            "keys": {"anthropic": "llm-key", "openai": "embedding-key"},
        }
    )


def committed(prefixes: tuple[int, ...] = (256,), state: str = "active") -> dict[str, Any]:
    """A committed configuration row: a sealed envelope and a completed rebuild's recipe."""
    setup = _setup()
    space = setup.embedding
    identity = uuid4()
    manifest = RebuildManifest(
        identity,
        fingerprint(
            space.provider, space.model, space.dimensions, space.base_url, space.send_dimensions
        ),
        tuple(
            RebuildTablePlan(
                table,
                uuid4(),
                "ReplacingMergeTree",
                ("embedding",),
                "a" * 64,
                uuid4(),
                uuid4(),
                uuid4(),
                0,
            )
            for table in REBUILD_TABLES
        ),
        prefixes,
    )
    return {
        "config_id": str(identity),
        "parent_id": "",
        "state": state,
        "version": 100,
        "envelope": seal_configuration(setup, {}),
        "progress": json.dumps({"phase": "activate", "manifest": manifest.to_dict()}),
    }


def _served(out: str) -> dict[str, tuple[str, str]]:
    found = re.findall(r"^served (\w+) = (.*) \((\w+)\)$", out, re.M)
    return {name: (value, source) for name, value, source in found}


def test_reads_run_under_the_committed_configuration(capsys: Any) -> None:
    ch = FakeCH(dim=1536)
    ch.configs = [committed()]
    counting(ch)
    counting(ch, "loom.code_chunks")
    rc, out = run(ch, capsys=capsys)
    served = _served(out)
    for name in (
        "embedding_provider",
        "embedding_model",
        "embedding_dim",
        "code_vector_tables",
        "code_search_vector_models",
    ):
        assert served[name][1] == "dashboard", name
    for name in (
        "code_search_vector_model_default",
        "embedding_base_url",
        "embedding_send_dimensions",
    ):
        assert served[name][1] == "default", name
    assert served["embedding_model"][0] == "'text-embedding-3-small'"
    assert served["code_search_vector_models"][0] == "'prefix:256:text-embedding-3-small'"
    probes = [c for c in ch.calls if "round(cosineDistance" in c[0]]
    assert probes
    for sql, params, _ in probes:
        assert params["dim"] == 1536
        if "{model:String}" in sql:
            assert params["model"] == "text-embedding-3-small"
    # the prefix label routes to the uncoded prefix table and is reported, not probed
    assert "second label 'prefix:256:text-embedding-3-small': loom.code_chunks_prefix plain" in out
    assert rc == 0


def test_a_served_prefix_default_follows_the_environment_default(
    capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_vector_model_default", "prefix:256:fake-ngram-3072")
    ch = FakeCH(dim=1536)
    ch.configs = [committed()]
    _, out = run(ch, capsys=capsys)
    assert _served(out)["code_search_vector_model_default"] == (
        "'prefix:256:text-embedding-3-small'",
        "dashboard",
    )


def test_with_no_committed_row_the_environment_serves(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    rc, out = run(ch, "--read", "fact_leg", capsys=capsys)
    served = _served(out)
    assert served["embedding_model"] == ("'fake-ngram-3072'", served["embedding_model"][1])
    assert all(source in ("env", "default") for _, source in served.values())
    assert rc == 0


def test_saved_local_server_uses_the_stored_host_permission(monkeypatch, capsys):
    ch = FakeCH(dim=1536)
    config = _setup().model_dump()
    config["llm"] = {"provider": "local", "model": "custom", "base_url": "http://models.example/v1"}
    saved = seal_configuration(ProviderSetupInput.model_validate(config), {})
    ch.configs = [{**committed(), "envelope": saved}]
    counting(ch)
    monkeypatch.setattr(
        runtime_overrides,
        "load",
        _snapshot({"model_endpoint_insecure_allowed": '{"models.example":"model server"}'}),
    )
    rc, out = run(ch, capsys=capsys)
    assert rc == 0, out


def test_served_settings_equal_what_the_server_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from server.core.model_work_gate import ModelWorkGate

    rows = [committed()]
    served = provider_runtime.served_settings(rows)
    gate = ModelWorkGate()
    monkeypatch.setattr(provider_runtime, "get_model_work_gate", lambda: gate)
    monkeypatch.setattr(provider_runtime, "_refresh_calibration", AsyncMock())
    monkeypatch.setattr(provider_runtime, "drain_task_sets", AsyncMock(return_value=True))
    monkeypatch.setattr(provider_runtime, "_applied_version", "")
    monkeypatch.setattr(provider_runtime, "_maintenance_config_id", None)
    monkeypatch.setattr(provider_runtime, "_refused", None)
    monkeypatch.setattr(provider_runtime, "_refusal_logged", "")
    monkeypatch.setattr(provider_runtime, "settings", settings.model_copy(deep=True))
    asyncio.run(provider_runtime.load_active_configuration(rows))
    loaded = {name: getattr(provider_runtime.settings, name) for name in served}
    assert served == loaded
    provider_runtime.llm_client.reset()
    provider_runtime.embedder.reset()


@pytest.mark.parametrize("refusal", ["pending", "gateway", "unreadable"])
def test_a_refused_configuration_exits_before_any_probe(
    refusal: str, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = FakeCH()
    counting(ch)
    row = committed()
    if refusal == "pending":
        ch.configs = [{**committed(), "state": "rebuilding", "version": 101}, row]
    elif refusal == "gateway":
        monkeypatch.setattr(
            provider_runtime, "gateway_refusal", lambda setup: "the gateway refuses"
        )
        ch.configs = [row]
    else:
        ch.configs = [{**row, "envelope": "not-an-envelope"}]
    rc, out = run(ch, capsys=capsys)
    assert rc == 2 and "REFUSED: served model configuration" in out
    assert not any("cosineDistance" in c[0] for c in ch.calls)


# -- labels --------------------------------------------------------------------------


def test_a_counting_namespace_under_another_label_is_a_label_mismatch(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch, "loom.qa_item_embeddings")
    ch.mismatch["loom.memory_embeddings"] = [("o1", "n1", 0, 30_000, ["old-model"])]
    rc, out = run(ch, capsys=capsys)
    assert rc == 2 and "LABEL MISMATCH" in out and "o1/n1" in out


def test_label_check_scope(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch, "loom.qa_item_embeddings")
    run(ch, "--read", "tracker_embed", capsys=capsys)
    assert not any("groupUniqArray" in c[0] for c in ch.calls)
    ch = FakeCH()
    counting(ch)
    rc, _ = run(ch, "--read", "fact_leg", capsys=capsys)
    sent = [c for c in ch.calls if "groupUniqArray" in c[0]]
    assert rc == 0 and len(sent) == 1
    assert "e.embedding_model = {model:String}" not in sent[0][0].split("WHERE", 1)[1]
    assert "HAVING n >= {counting:UInt64} AND served = 0" in sent[0][0]


def test_without_a_cache_label_the_labels_are_listed(capsys: Any) -> None:
    ch = FakeCH()
    ch.labels = [("compatible:abc", 3072, 12), (CACHE, 1536, 3)]
    rc, out = run(ch, "--no-cache", capsys=capsys)
    assert rc == 2
    assert "cache label 'compatible:abc' dim 3072 rows 12" in out


def test_the_cache_label_must_hold_the_served_width(capsys: Any) -> None:
    ch = FakeCH()
    ch.labels = [(CACHE, 1536, 40)]
    rc, out = run(ch, capsys=capsys)
    assert rc == 2 and "served width 3072" in out
    # under a committed 1536 over an environment's 3072, the 1536 label passes
    ch = FakeCH(dim=1536)
    ch.labels = [(CACHE, 1536, 40)]
    ch.configs = [committed()]
    rc, _ = run(ch, capsys=capsys)
    assert rc == 2  # no read set anywhere, but past the width check
    assert any("round(" not in c[0] and "GROUP BY o, ns" in c[0] for c in ch.calls)
    ch = FakeCH(dim=1536)
    ch.labels = [(CACHE, 3072, 40)]
    ch.configs = [committed()]
    rc, out = run(ch, capsys=capsys)
    assert rc == 2 and "served width 1536" in out


def test_rows_label_is_the_served_label_never_the_cache_label(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    run(ch, "--read", "fact_leg", capsys=capsys)
    sent = [p for sql, p, _ in ch.calls if "round(" in sql]
    assert sent and all(p["model"] == "fake-ngram-3072" for p in sent)


def test_the_code_chunk_reads_follow_the_served_table_map(
    capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "embedding_dim", 256)
    monkeypatch.setattr(settings, "embedding_model", "fake-ngram-256")
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({"fake-ngram-256": {"table": "loom.code_chunks_256", "dim": 256}}),
    )
    ch = FakeCH(dim=256)
    ch.codecs[("code_chunks_256", "embedding")] = "CODEC(Quantized('rabitq', 256, 0))"
    counting(ch, "loom.code_chunks_256")
    rc, _ = run(ch, "--read", "code_chunks", capsys=capsys)
    assert rc == 0
    assert all("FROM loom.code_chunks_256 FINAL" in c[0] for c in ch.calls if "round(" in c[0])


@pytest.mark.parametrize("coded", [False, True])
def test_a_second_label_is_reported_and_blocks_only_where_coded(
    coded: bool, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_vector_models", "prefix:256:fake-ngram-3072")
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps(
            {"prefix:256:fake-ngram-3072": {"table": "loom.code_chunks_prefix", "dim": 256}}
        ),
    )
    ch = FakeCH()
    if coded:
        ch.codecs[("code_chunks_prefix", "embedding")] = "CODEC(Quantized('rabitq', 256, 0))"
    ch.second["loom.code_chunks_prefix"] = 25_000
    counting(ch)
    rc, out = run(ch, "--read", "fact_leg", capsys=capsys)
    assert ("plain, read exact" in out) is not coded
    assert rc == (2 if coded else 0)
    assert not any(
        p.get("model") == "prefix:256:fake-ngram-3072" for sql, p, _ in ch.calls if "round(" in sql
    )


# -- the settings in force -----------------------------------------------------------


def test_the_multipliers_are_the_ones_in_force(
    capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        runtime_overrides, "load", _snapshot({"vector_codes_first_multiplier_memory": 6.0})
    )
    monkeypatch.setattr(settings, "code_search_cards_fetch_multiplier", 12.0)
    ch = FakeCH()
    counting(ch)
    counting(ch, "loom.code_summaries")
    rc, out = run(ch, capsys=capsys)
    found = lines(out)
    for name in ("fact_leg", "past_time_vector_leg"):
        assert found[name]["multiplier"] == 6.0 and found[name]["multiplier_source"] == "override"
    assert found["code_cards"]["multiplier"] == 12.0
    sent = {
        c[2]["vector_search_index_fetch_multiplier"]
        for c in ch.probes(1)
        if "code_summaries" in c[0]
    }
    assert sent == {12.0}
    assert rc == 0


def test_without_an_override_the_catalog_multiplier_is_sent(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    _, out = run(ch, "--read", "fact_leg", capsys=capsys)
    fact = lines(out)["fact_leg"]
    assert fact["multiplier"] == 5.0 and fact["multiplier_source"] == "default"


def test_a_short_limit_is_probed_at_the_shortlist_floor(
    capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LIMIT 3 at x5 would rescore 15 rows; the server sends 90.5 / 3 for the 90-row
    floor, and so does the probe, under the floor in force."""
    ch = FakeCH()
    counting(ch)
    rc, out = run(ch, "--read", "derived_date_seed", capsys=capsys)
    seed = lines(out)["derived_date_seed"]
    assert seed["multiplier"] == 5.0 and seed["sent_multiplier"] == 90.5 / 3
    assert {c[2]["vector_search_index_fetch_multiplier"] for c in ch.probes(1)} == {90.5 / 3}
    assert rc == 0

    settings_overrides.reset()
    monkeypatch.setattr(
        runtime_overrides, "load", _snapshot({"vector_search_quantized_min_shortlist": 0})
    )
    ch = FakeCH()
    counting(ch)
    run(ch, "--read", "derived_date_seed", capsys=capsys)
    assert {c[2]["vector_search_index_fetch_multiplier"] for c in ch.probes(1)} == {5.0}


# -- read sets and probes ------------------------------------------------------------


def test_read_sets_are_the_cells_largest_counting_namespaces(capsys: Any) -> None:
    ch = FakeCH()
    counting(
        ch,
        "loom.memory_embeddings",
        ("o1", "big", 40_000),
        ("o2", "mid", 30_000),
        ("o3", "edge", 25_000),
        ("o4", "small", 24_999),
    )
    _, out = run(ch, "--read", "fact_leg", "--read-sets", "3", capsys=capsys)
    sets = lines(out)["fact_leg"]["read_sets"]
    assert [(s["org"], s["namespace"]) for s in sets] == [
        ("o1", "big"),
        ("o2", "mid"),
        ("o3", "edge"),
    ]
    cache_orgs = [
        p["org"] for sql, p, _ in ch.calls if sql.startswith("SELECT key FROM loom.embedding_cache")
    ]
    assert cache_orgs == ["o1", "o2", "o3"]
    for sql, p, _ in ch.calls:
        if "round(" in sql:
            assert p["org"] in ("o1", "o2", "o3")
    listed = next(sql for sql, _, _ in ch.calls if "GROUP BY o, ns" in sql)
    assert "{org:String}" not in listed and "{ns:String}" not in listed


def test_a_probe_counts_only_over_unchanged_patch_free_rows(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    counts = iter([30_000, 30_001] + [30_000] * 1000)
    ch.count = lambda params: next(counts)
    patches = iter([0, 0, 0, 1] + [0] * 1000)  # codecs, probe 1 before/after, probe 2 before/after
    ch.patches = lambda: next(patches)
    _, out = run(ch, "--read", "fact_leg", capsys=capsys)
    fact = lines(out)["fact_leg"]["read_sets"][0]
    assert fact["not_counted"] == {
        "rows changed during the probe": 1,
        "patch parts, where the served reads are exact": 1,
    }
    assert fact["probes"] == vcr.PROBES


def test_a_stored_rows_own_vector_is_skipped(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    ch.exact = lambda params: (
        [0.0, 0.2] if params["q"] == [1.0] else [0.1 + i / 1000 for i in range(60)]
    )
    _, out = run(ch, "--read", "fact_leg", capsys=capsys)
    fact = lines(out)["fact_leg"]
    assert fact["read_sets"][0]["not_counted"] == {"a stored row's own vector": 1}
    assert fact["probes"] == vcr.PROBES


# -- verdicts ------------------------------------------------------------------------


def _missing(recalls: list[float]) -> Any:
    seq = iter(recalls)

    def coded(exact: list[float], params: dict[str, Any]) -> list[float]:
        keep = round(next(seq, 1.0) * len(exact))
        return exact[:keep] + [0.99] * (len(exact) - keep)

    return coded


@pytest.mark.parametrize(
    ("recalls", "vectors", "verdict", "rc"),
    [
        ([1.0] * 19 + [0.95], 40, "PASS", 0),
        ([1.0] * 19, 19, "NOT ENOUGH", 2),
        ([0.9 + 0.1 / 3], 5, "FAIL", 1),
        ([0.9666] * 10 + [1.0] * 10, 40, "FAIL", 1),
    ],
)
def test_verdict_and_exit(
    recalls: list[float], vectors: int, verdict: str, rc: int, capsys: Any
) -> None:
    ch = FakeCH()
    counting(ch)
    ch.vectors["o1"] = [[float(i + 1)] for i in range(vectors)]
    ch.coded = _missing(recalls)
    got, out = run(ch, "--read", "fact_leg", capsys=capsys)
    assert lines(out)["fact_leg"]["verdict"] == verdict
    assert got == rc


def test_probes_pool_across_orgs(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch, "loom.memory_embeddings", ("o1", "a", 40_000), ("o2", "b", 30_000))
    ch.vectors = {
        "o1": [[float(i + 1)] for i in range(12)],
        "o2": [[float(i + 1)] for i in range(8)],
    }
    rc, out = run(ch, "--read", "fact_leg", capsys=capsys)
    fact = lines(out)["fact_leg"]
    assert [s["probes"] for s in fact["read_sets"]] == [12, 8]
    assert fact["verdict"] == "PASS" and rc == 0


def test_no_read_set_does_not_block_a_pass_but_none_anywhere_exits_2(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    rc, out = run(ch, capsys=capsys)
    found = lines(out)
    assert found["fact_leg"]["verdict"] == "PASS"
    assert found["knowledge_scan"]["verdict"] == "NO READ SET"
    assert rc == 0
    rc, _ = run(FakeCH(), capsys=capsys)
    assert rc == 2


def test_the_knowledge_scan_measures_only_derived_shadows(capsys: Any) -> None:
    """The knowledge scan reads the vectors of every namespace but a derived shadow, an
    access mirror's too, from the copy, which knowledge_copy probes: the chunks of no
    other namespace form a read set."""
    ch = FakeCH()
    counting(ch, "loom.chunks")
    run(ch, "--read", "knowledge_scan", capsys=capsys)
    [sets] = [sql for sql, _, _ in ch.calls if "GROUP BY o, ns" in sql]
    assert sets.endswith(
        f"AND {naming.shadow_name_sql()} GROUP BY o, ns HAVING n >= {{counting:UInt64}} "
        "ORDER BY n DESC LIMIT {sets:UInt32}"
    )


def test_a_plain_column_is_reported_and_does_not_block(capsys: Any) -> None:
    ch = FakeCH()
    del ch.codecs[("chunks", "embedding")]
    counting(ch)
    counting(ch, "loom.chunks")
    rc, out = run(ch, capsys=capsys)
    assert lines(out)["knowledge_scan"]["verdict"] == "PLAIN"
    assert not any("loom.chunks" in sql for sql, _, _ in ch.calls if "round(" in sql)
    assert rc == 0


def test_a_codec_of_another_width_exits_2(capsys: Any) -> None:
    ch = FakeCH()
    ch.codecs[("memory_embeddings", "embedding")] = "CODEC(Quantized('rabitq', 1536, 0))"
    counting(ch)
    rc, out = run(ch, "--read", "fact_leg", capsys=capsys)
    assert rc == 2 and "coded at width 1536" in out


# -- stored-row probes, the cache sample and errors ----------------------------------


@pytest.mark.parametrize(
    "name", ["memory_set_peer_scan", "conflict_resolver_nearest", "memory_copy_conflict"]
)
def test_a_read_that_serves_a_stored_rows_vector_is_probed_with_stored_rows(
    name: str, capsys: Any
) -> None:
    """The query is a sampled row's own vector with that row left out, as the read
    serves it: no cached vector is read, and a peer at distance 0 counts."""
    read = _entry(name)
    ch = FakeCH()
    counting(ch, read.table)
    ch.exact = lambda params: [0.0] + [0.1 + i / 1000 for i in range(31)]
    rc, out = run(ch, "--read", name, capsys=capsys)
    assert rc == 0 and lines(out)[name]["probes"] == vcr.PROBES
    assert not any(sql.startswith("SELECT key FROM loom.embedding_cache") for sql, _, _ in ch.calls)
    sampled = [c for c in ch.calls if c[0].startswith("SELECT agent, user_id")]
    assert len(sampled) == 2 and "ORDER BY rand()" in sampled[0][0]
    sent = ch.probes(0)
    assert all(
        sql.endswith(
            f"AND {read.self_excluded} ORDER BY cosineDistance(embedding, "
            f"{{q:Array(Float32)}}) ASC LIMIT {read.limit}"
        )
        for sql, _, _ in sent
    )
    first = sent[0][1]
    row = {"a": "a", "u": "-", "s": "-", "k": "k0", "self_key": "k0", "q": [1.0]}
    assert {name: first[name] for name in row} == row


def test_the_cache_is_sampled_once_per_org_under_final(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)
    counting(ch, "loom.memory_chunks")
    run(ch, "--read", "fact_leg", capsys=capsys)
    run(ch, capsys=capsys)
    keys = [sql for sql, _, _ in ch.calls if sql.startswith("SELECT key FROM loom.embedding_cache")]
    # one per run: every read of the second run shares its draw
    assert len(keys) == 2 and all("embedding_cache FINAL" in sql for sql in keys)
    vectors = [c for c in ch.calls if c[0].startswith("SELECT embedding FROM loom.embedding_cache")]
    assert all("FINAL" in sql and "key IN {keys:Array(String)}" in sql for sql, _, _ in vectors)
    assert len(vectors[0][1]["keys"]) == vcr.SAMPLE


def test_an_error_exits_2_never_1(capsys: Any) -> None:
    ch = FakeCH()
    counting(ch)

    def broken(params: dict[str, Any]) -> int:
        raise RuntimeError("Code: 159. Timeout exceeded")

    ch.count = broken
    rc, out = run(ch, "--read", "fact_leg", capsys=capsys)
    assert rc == 2 and "ERROR: RuntimeError: Code: 159" in out


def test_a_refused_connection_exits_2(capsys: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.schema import migrate

    def refused() -> Any:
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(migrate, "client", refused)
    rc = vcr.main(["--cache-model", CACHE])
    assert rc == 2 and "ERROR: ConnectionRefusedError" in capsys.readouterr().out


def test_a_served_url_prints_masked(capsys: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_base_url", "https://user:key@host.example/v1")
    ch = FakeCH()
    counting(ch)
    _, out = run(ch, "--read", "fact_leg", capsys=capsys)
    assert "user:key" not in out
    assert _served(out)["embedding_base_url"][0] == "'https://***@host.example/v1'"


@pytest.mark.parametrize("shortlist", [0, 1000])
def test_an_alias_label_is_probed_under_its_own_label(
    shortlist: int, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `ctx:` label's rows are coded chunk rows embedded by the served model, so the
    cache's vectors are its queries; its read binds the shortlist's LIMIT when on."""
    alias = "ctx:fake-ngram-3072"
    monkeypatch.setattr(settings, "code_search_vector_models", alias)
    monkeypatch.setattr(settings, "code_search_vector_shortlist", shortlist)
    ch = FakeCH()
    ch.second["loom.code_chunks"] = 30_000
    counting(ch, "loom.code_chunks")
    rc, out = run(ch, "--read", "code_chunks", capsys=capsys)
    assert rc == 0, out
    found = lines(out)
    assert found["code_chunks"]["limit"] == 200
    assert found[f"code_chunks {alias}"]["limit"] == (shortlist or 200)
    models = {p["model"] for sql, p, _ in ch.calls if "round(" in sql}
    assert models == {"fake-ngram-3072", alias}


def test_an_alias_label_skips_the_label_check(capsys: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ingest writes chunk rows under the rows label only: a large namespace with no rows
    under the alias label is checked under the rows label, never refused for the alias."""
    monkeypatch.setattr(settings, "code_search_vector_models", "ctx:fake-ngram-3072")
    ch = FakeCH()
    counting(ch, "loom.code_chunks")
    ch.mismatch["loom.code_chunks"] = [("o1", "n1", 0, 30_000, ["fake-ngram-3072"])]
    rc, out = run(ch, "--read", "code_chunks", capsys=capsys)
    assert rc == 0 and "LABEL MISMATCH" not in out, out
    checked = [p["model"] for sql, p, _ in ch.calls if "groupUniqArray" in sql]
    assert checked == ["fake-ngram-3072"]


@pytest.mark.parametrize(
    ("name", "table", "limit"),
    [
        # the reranker's head of 30 rows, fused three times
        ("knowledge_scan", "loom.chunks", 90),
        # and the keyed read's spare keys
        ("knowledge_copy", "loom.chunk_ivf", 100),
    ],
)
def test_the_knowledge_limits_follow_a_default_reranker(
    capsys: Any, monkeypatch: pytest.MonkeyPatch, name: str, table: str, limit: int
) -> None:
    from server.knowledge.app import knowledge_search

    monkeypatch.setattr(knowledge_search, "_rerank_endpoint", lambda asked: "a-reranker")
    ch = FakeCH()
    counting(ch, table)
    rc, out = run(ch, "--read", name, capsys=capsys)
    assert rc == 0 and lines(out)[name]["limit"] == limit
    assert ch.probes(1) and all(sql.endswith(f"LIMIT {limit}") for sql, _, _ in ch.probes(1))


@pytest.mark.parametrize(("candidates", "rows"), [(200, 400), (600, None)])
def test_the_copy_conflict_read_follows_the_conflict_candidates(
    capsys: Any, monkeypatch: pytest.MonkeyPatch, candidates: int, rows: int | None
) -> None:
    """A write's conflict check of `memory_conflict_candidates_max` candidates asks an
    `ivf` scope's clusters for twice as many value rows; past half
    `vector_index_candidate_ceiling` it scans and sends no clustered read, so none is
    probed, the run names it with the reason, and a run of it alone ends NOT SENT."""
    monkeypatch.setattr(
        runtime_overrides, "load", _snapshot({"memory_conflict_candidates_max": candidates})
    )
    ch = FakeCH()
    counting(ch, "loom.memory_ivf")
    rc, out = run(ch, "--read", "memory_copy_conflict", capsys=capsys)
    unsent = (
        f"not sent memory_copy_conflict: memory_conflict_candidates_max {candidates} passes "
        f"half vector_index_candidate_ceiling {settings.vector_index_candidate_ceiling}"
    )
    if rows is None:
        assert "memory_copy_conflict" not in lines(out) and not ch.probes(1)
        assert unsent in out.splitlines()
        assert rc == 0 and out.splitlines()[-1] == "verdict NOT SENT"
        counting(ch)  # a full run names it and passes on the reads it sends
        rc, out = run(ch, capsys=capsys)
        assert unsent in out.splitlines() and "memory_copy_conflict" not in lines(out)
        assert rc == 0 and out.splitlines()[-1].startswith("verdict PASS")
    else:
        assert rc == 0 and lines(out)["memory_copy_conflict"]["limit"] == rows
        assert ch.probes(1) and all(sql.endswith(f"LIMIT {rows}") for sql, _, _ in ch.probes(1))
        assert not any(ln.startswith("not sent") for ln in out.splitlines())


def test_with_the_indexes_switched_off_no_memory_copy_read_is_probed(
    capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At `vector_index_memory_budget_bytes` 0 the server scans in place of every memory
    copy read (`budget.switched_off`): none is probed, so a copy whose codes would keep no
    top hit fails no run, the run names each with the setting, and a run of one alone ends
    NOT SENT."""
    monkeypatch.setattr(
        runtime_overrides, "load", _snapshot({"vector_index_memory_budget_bytes": 0})
    )
    unsent = {
        name: f"not sent {name}: vector_index_memory_budget_bytes 0 turns every index off"
        for name in _COPY_READS
    }
    for name in _COPY_READS:
        ch = FakeCH()
        counting(ch, _entry(name).table)
        ch.coded = lambda exact, params: []  # a probe would keep none of the exact hits
        rc, out = run(ch, "--read", name, capsys=capsys)
        assert name not in lines(out) and not ch.probes(1), name
        assert unsent[name] in out.splitlines(), name
        assert rc == 0 and out.splitlines()[-1] == "verdict NOT SENT", name
    ch = FakeCH()
    for table in ("loom.memory_embeddings", "loom.memory_ivf", "loom.memory_chunk_ivf"):
        counting(ch, table)
    rc, out = run(ch, capsys=capsys)
    assert [ln for ln in out.splitlines() if ln.startswith("not sent")] == list(unsent.values())
    assert not set(_COPY_READS) & set(lines(out))
    assert "knowledge_copy" in lines(out)  # the server still sends the knowledge copy
    assert rc == 0 and out.splitlines()[-1].startswith("verdict PASS")


def test_a_copy_read_counts_only_the_namespaces_its_copy_serves(capsys: Any) -> None:
    """A copy read's read sets are the namespaces whose memory method is `ivf` with the
    copy built; the conflict read's only those whose generation names centroids: a copy
    read as one cluster is sent the search's reads, which read it whole, and no conflict
    read (`memory_vector_leg._peer_copy_rows`)."""
    served = {
        "memory_copy": ["routed", "whole"],
        "memory_chunk_copy": ["routed", "whole"],
        "memory_copy_conflict": ["routed"],
    }
    for name, namespaces in served.items():
        read = _entry(name)
        ch = FakeCH()
        sets = [("o1", "routed", 40_000), ("o1", "whole", 35_000), ("o1", "scanned", 30_000)]
        ch.sets[read.table] = sets
        ch.state = [
            *_serving_rows("o1", "routed", generation="2:t"),
            *_serving_rows("o1", "whole", generation=""),
        ]
        rc, out = run(ch, "--read", name, "--read-sets", "5", capsys=capsys)
        assert rc == 0
        assert [s["namespace"] for s in lines(out)[name]["read_sets"]] == namespaces


# -- the ceiling ---------------------------------------------------------------------


def _passed(rows: int, probes: int = vcr.PROBES) -> vcr.ReadSet:
    return vcr.ReadSet("o", "n", rows, recalls=[1.0] * probes)


def _entry(name: str) -> vcr.Read:
    return next(r for r in vcr.CODED_READS if r.name == name)


def test_the_ceiling_is_the_smallest_largest_pass_on_memory_embeddings() -> None:
    results = {
        _entry("fact_leg"): [_passed(400_000)],
        _entry("memory_set_peer_scan"): [_passed(500_000), _passed(30_000)],
        _entry("code_answer_cache"): [_passed(26_000)],
    }
    assert vcr.ceiling(results) == 400_000
    assert vcr.ceiling({_entry("code_answer_cache"): [_passed(26_000)]}) == vcr.COUNTING_ROWS
    assert vcr.ceiling({_entry("fact_leg"): [_passed(2_000_000)]}) == 1_000_000
    # a read that passed only pooled covers no namespace past the counting size
    pooled = {
        _entry("fact_leg"): [_passed(400_000)],
        _entry("derived_date_seed"): [_passed(300_000, 12), _passed(200_000, 8)],
        _entry("conflict_resolver_nearest"): [],
    }
    assert vcr.ceiling(pooled) == vcr.COUNTING_ROWS


@pytest.mark.parametrize(
    ("recalls", "vectors", "last"),
    [
        ([1.0] * 20, 40, "verdict PASS; ceiling 30000 rows"),
        ([0.9], 5, "verdict FAIL"),
        ([1.0] * 19, 19, "verdict NOT ENOUGH"),
    ],
)
def test_the_ceiling_prints_only_after_a_pass(
    recalls: list[float], vectors: int, last: str, capsys: Any
) -> None:
    ch = FakeCH()
    counting(ch)
    ch.vectors["o1"] = [[float(i + 1)] for i in range(vectors)]
    ch.coded = _missing(recalls)
    _, out = run(ch, "--read", "fact_leg", capsys=capsys)
    assert out.splitlines()[-1] == last


# -- the census ----------------------------------------------------------------------

_Function = ast.FunctionDef | ast.AsyncFunctionDef


def _canonical(text: str) -> str:
    """Text with its whitespace and braces gone: a bound `{org:String}` and an f-string's
    `{{org:String}}` read alike."""
    return re.sub(r"[\s{}]", "", text)


def _own_nodes(fn: _Function) -> list[ast.AST]:
    """The nodes of `fn`, those of a function nested in it left out: a call there is not
    `fn`'s own."""
    nested = {
        id(n)
        for inner in ast.walk(fn)
        if inner is not fn and isinstance(inner, _Function)
        for n in ast.walk(inner)
    }
    return [n for n in ast.walk(fn) if id(n) not in nested]


def _dotted(rel: str) -> str:
    return rel.removesuffix(".py").replace("/", ".")


def _server_files(pattern: re.Pattern[str]) -> Iterator[tuple[str, ast.Module]]:
    """Each file under server/ whose text `pattern` matches, parsed."""
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text()
        if pattern.search(text):
            yield path.relative_to(ROOT).as_posix(), ast.parse(text)


def _names_one_of(
    rel: str, tree: ast.Module, module: str, wanted: set[str]
) -> Callable[[ast.AST], bool]:
    """The check of whether an expression of `rel` names one of `wanted`, names `module`
    defines: by its own name in `module` itself, by the name `rel` imports it as, or as an
    attribute of a name `rel` binds the module to (a dotted path for a bare `import`)."""
    parent, _, leaf = module.rpartition(".")
    local = set(wanted) if rel == f"{module.replace('.', '/')}.py" else set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == module:
            local |= {a.asname or a.name for a in node.names if a.name in wanted}
        elif isinstance(node, ast.ImportFrom) and node.module == parent:
            modules |= {a.asname or a.name for a in node.names if a.name == leaf}
        elif isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == module}

    def names(expr: ast.AST) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in local
        return (
            isinstance(expr, ast.Attribute)
            and expr.attr in wanted
            and ast.unparse(expr.value) in modules
        )

    return names


def _annotated_with(annotation: ast.expr | None, names_class: Callable[[ast.AST], bool]) -> bool:
    return annotation is not None and any(names_class(n) for n in ast.walk(annotation))


def _record_tables(rel: str, fn: _Function, table: ast.Attribute) -> list[str]:
    """The tables a call's `table=<parameter>.<field>` names: that field of each record of
    the parameter's annotated class that `rel` holds at module level. They are read from
    the imported module, since a record names its table through another module's
    constant. A record built anywhere else would go unseen, so none may be
    (`_record_builds`)."""
    assert isinstance(table.value, ast.Name), f"{rel}:{fn.name} names no parameter's field"
    args = (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
    annotated = {a.arg: a.annotation for a in args}
    record = annotated.get(table.value.id)
    assert isinstance(record, ast.Name), f"{rel}:{fn.name}: {table.value.id} names no record"
    module = importlib.import_module(_dotted(rel))
    of_class = getattr(module, record.id)
    held = {k: v for k, v in vars(module).items() if isinstance(v, of_class)}
    assert held, f"{rel} holds no {record.id} at module level"
    built = _record_builds(module.__name__, record.id, tuple(sorted(held)))
    assert not built, f"a {record.id} is built outside {rel}'s module-level records: {built}"
    return sorted({str(getattr(v, table.attr)) for v in held.values()})


def _record_fields(rel: str, tree: ast.Module, module: str, of_class: str) -> dict[str, set[str]]:
    """The fields annotated with `of_class` of each class `rel` defines that has one
    (`Kind.copy: copy_repo.Copy`), by class."""
    names_class = _names_one_of(rel, tree, module, {of_class})
    found = {
        c.name: {
            n.target.id
            for n in c.body
            if isinstance(n, ast.AnnAssign)
            and isinstance(n.target, ast.Name)
            and _annotated_with(n.annotation, names_class)
        }
        for c in ast.walk(tree)
        if isinstance(c, ast.ClassDef)
    }
    return {name: fields for name, fields in found.items() if fields}


def _builds_in(
    rel: str,
    tree: ast.Module,
    module: str,
    of_class: str,
    records: set[str],
    fields: Collection[str] = (),
) -> list[str]:
    """`rel:line` of each call in `tree` that builds a record of `of_class`, the class
    `module` defines, other than the value of a module-level assignment in `module`
    itself, which the module then holds: a call of the class or of its `_make`, or a
    `_replace` or `dataclasses.replace` of one of `module`'s `records`, of a name
    annotated with the class, or of an attribute named one of `fields`, those a class
    `rel` names holds a record in. A record copied through a name of no stated type, or
    through a field of a class `rel` does not name, is not seen."""
    names_class = _names_one_of(rel, tree, module, {of_class})
    names_record = _names_one_of(rel, tree, module, records)
    params = [
        a
        for fn in ast.walk(tree)
        if isinstance(fn, _Function)
        for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
    ]
    assigned = [n for n in ast.walk(tree) if isinstance(n, ast.AnnAssign)]
    typed = {a.arg for a in params if _annotated_with(a.annotation, names_class)} | {
        n.target.id
        for n in assigned
        if isinstance(n.target, ast.Name) and _annotated_with(n.annotation, names_class)
    }

    def a_record(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Name) and expr.id in typed:
            return True
        return names_record(expr) or (isinstance(expr, ast.Attribute) and expr.attr in fields)

    own = rel == f"{module.replace('.', '/')}.py"
    kept = {id(n.value) for n in tree.body if own and isinstance(n, ast.Assign | ast.AnnAssign)}
    found = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or id(call) in kept:
            continue
        func = call.func
        attr = func.attr if isinstance(func, ast.Attribute) else ""
        source = func.value if isinstance(func, ast.Attribute) else func
        built = (
            names_class(func)
            or (attr == "_make" and names_class(source))
            or (attr == "_replace" and a_record(source))
        )
        copied = ast.unparse(func) in ("replace", "dataclasses.replace") and bool(call.args)
        if built or (copied and a_record(call.args[0])):
            found.append(f"{rel}:{call.lineno}")
    return found


@functools.cache
def _record_builds(module: str, of_class: str, records: tuple[str, ...]) -> tuple[str, ...]:
    """`_builds_in` over every file under server/ that names the class, a record or a
    class with a field that holds one, each with the fields of those it names."""
    named = re.compile(rf"\b({'|'.join(map(re.escape, (of_class, *records)))})\b")
    trees = dict(_server_files(named))
    holders = {
        (_dotted(rel), cls): fields
        for rel, tree in trees.items()
        for cls, fields in _record_fields(rel, tree, module, of_class).items()
    }
    if holders:
        by_name = re.compile(rf"\b({'|'.join(re.escape(cls) for _, cls in holders)})\b")
        trees |= dict(_server_files(by_name))

    def fields(rel: str, tree: ast.Module) -> set[str]:
        return {
            field
            for (home, cls), held in holders.items()
            if any(map(_names_one_of(rel, tree, home, {cls}), ast.walk(tree)))
            for field in held
        }

    return tuple(
        built
        for rel, tree in sorted(trees.items())
        for built in _builds_in(rel, tree, module, of_class, set(records), fields(rel, tree))
    )


@functools.cache
def _named_elsewhere(module: str, name: str) -> tuple[str, ...]:
    """`rel:line` of each place a file under server/ other than `module`'s own imports
    `name` from it or reads it as an attribute of the module."""
    found = []
    for rel, tree in _server_files(re.compile(rf"\b{re.escape(name)}\b")):
        if rel != f"{module.replace('.', '/')}.py":
            names = _names_one_of(rel, tree, module, {name})
            found += [
                f"{rel}:{n.lineno}"
                for n in ast.walk(tree)
                if (isinstance(n, ast.Attribute) and names(n))
                or (
                    isinstance(n, ast.ImportFrom)
                    and n.module == module
                    and any(a.name == name for a in n.names)
                )
            ]
    return tuple(found)


def _arguments(
    rel: str, tree: ast.Module, fn: _Function, name: str
) -> list[tuple[_Function, ast.expr]]:
    """Each call of `fn` in `rel`, by the function it is made in, with what it passes as
    `fn`'s parameter `name`, by keyword or by position. Only a private function that no
    other server file names and that `rel` calls by its name from its functions is
    followed: a caller elsewhere, or one handed the function itself, would go unseen."""
    assert fn.name.startswith("_"), f"{rel}:{fn.name} takes its table as a public parameter"
    elsewhere = _named_elsewhere(_dotted(rel), fn.name)
    assert not elsewhere, f"{rel}:{fn.name} is named outside its module: {elsewhere}"
    called = {id(c.func) for c in ast.walk(tree) if isinstance(c, ast.Call)}
    refs = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == fn.name]
    assert all(id(n) in called for n in refs), f"{rel} hands {fn.name} on uncalled"
    positional = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args)]
    found = []
    for caller in ast.walk(tree):
        if not isinstance(caller, _Function):
            continue
        for call in _own_nodes(caller):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
                continue
            if call.func.id != fn.name:
                continue
            passed = {k.arg: k.value for k in call.keywords}
            if name in positional and positional.index(name) < len(call.args):
                passed[name] = call.args[positional.index(name)]
            assert name in passed, f"{rel}:{caller.name} passes {fn.name} no {name}"
            found.append((caller, passed[name]))
    assert found and len(found) == len(refs), f"{rel} calls {fn.name} outside a function"
    return found


def _tables(
    rel: str,
    tree: ast.Module,
    fn: _Function,
    table: ast.expr,
    scopes: dict[int, dict[str, ast.expr]],
) -> list[tuple[str, str, str]]:
    """(function, resolution, table) of each site a call's `table=` argument in `fn`
    stands for: one site for a literal, a local bound to `code_vector_table` or a module
    string constant (its own or one it imports), one per record for a record's field, and
    for a parameter of a private function, the sites of what each of its callers in `rel`
    passes, named by the caller."""
    if isinstance(table, ast.Constant):
        return [(fn.name, "literal", str(table.value))]
    if isinstance(table, ast.Attribute):
        return [(fn.name, "module record", t) for t in _record_tables(rel, fn, table)]
    assert isinstance(table, ast.Name), f"{rel}:{fn.name} names no table"
    if table.id in {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}:
        return [
            site
            for caller, passed in _arguments(rel, tree, fn, table.id)
            for site in _tables(rel, tree, caller, passed, scopes)
        ]
    if table.id in scopes[id(fn)]:
        bound = scopes[id(fn)][table.id]
        assert isinstance(bound, ast.Call) and bound.func.id == "code_vector_table"  # type: ignore[attr-defined]
        return [(fn.name, "code_vector_table", "")]
    value = getattr(importlib.import_module(_dotted(rel)), table.id, None)
    assert isinstance(value, str), f"{rel}:{fn.name}: {table.id} names no table"
    return [(fn.name, "module constant", value)]


def _calls() -> list[tuple[str, str, str, str, str]]:
    """(file, function, resolution, table, column) of each site of a call: the function
    that makes it, or where a private function takes the table as a parameter, each
    caller that passes it, one site per record of a record's field (`_tables`). Each call
    passes its statement's `limit`, which sets the shortlist floor's multiplier."""
    found = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel == "server/core/vectors/search_settings.py":
            continue
        text = path.read_text()
        if "vector_search_settings(" not in text:
            continue
        tree = ast.parse(text)
        # The names each function binds, with those its enclosing function binds, which a
        # closure reads; `ast.walk` visits the enclosing function first.
        scopes: dict[int, dict[str, ast.expr]] = {}
        functions = [fn for fn in ast.walk(tree) if isinstance(fn, _Function)]
        for fn in functions:
            scopes[id(fn)] = {
                **scopes.get(id(fn), {}),
                **{
                    t.id: n.value
                    for n in ast.walk(fn)
                    if isinstance(n, ast.Assign)
                    for t in n.targets
                    if isinstance(t, ast.Name)
                },
            }
            for inner in ast.walk(fn):
                if inner is not fn and isinstance(inner, _Function):
                    scopes[id(inner)] = scopes[id(fn)]
        for fn in functions:
            for call in _own_nodes(fn):
                if not isinstance(call, ast.Call):
                    continue
                if not (
                    isinstance(call.func, ast.Name) and call.func.id == "vector_search_settings"
                ):
                    continue
                kw = {k.arg: k.value for k in call.keywords}
                assert "limit" in kw, f"{rel}:{fn.name} passes no limit"
                column = kw["column"].value if "column" in kw else "embedding"  # type: ignore[attr-defined]
                found += [
                    (rel, function, resolution, table, column)
                    for function, resolution, table in _tables(rel, tree, fn, kw["table"], scopes)
                ]
    return found


def _site_key(site: vcr.Site) -> tuple[str, str, str, str, str]:
    named = ("literal", "module constant", "module record")
    table = site.table if site.resolved in named else ""
    return (site.file, site.function, site.resolved, table, site.column)


_UNPROBED = (
    *vcr.SECOND_LABEL_READS,
    *vcr.SKIPPED_SHAPES,
    *vcr.BOUNDED_READS,
    *vcr.SAME_STATEMENT_READS,
)


def test_every_codes_first_call_has_exactly_one_entry() -> None:
    sites = [*vcr.CODED_READS, *_UNPROBED]
    keys = [_site_key(s) for s in sites]
    assert len(set(keys)) == len(keys)
    calls = _calls()
    assert sorted(calls) == sorted(keys)
    assert len({s.name for s in sites}) == len(sites)


_RECORDS = "server.memory.store.vector_copy"
_RECORD_MODULE = """
class Copy(NamedTuple):
    table: str
FACTS: Final = Copy(table="loom.a")
MORE = FACTS._replace(table="loom.b")
def chunks() -> Copy:
    return Copy(table="loom.c")
def moved(copy: Copy) -> Copy:
    return copy._replace(table="loom.d")
"""
_RECORD_CALLERS = """
import dataclasses
import server.memory.store.vector_copy
from server.memory.store import vector_copy as v
from server.memory.store.vector_copy import FACTS as F, Copy
OTHER = F._replace(table="loom.e")
BUILT = v.Copy(table="loom.f")
MADE = Copy._make(["loom.g"])
FULL = server.memory.store.vector_copy.FACTS._replace(table="loom.h")
def moved(copy: v.Copy | None) -> object:
    return dataclasses.replace(copy, table="loom.i")
def untyped(found):
    return found._replace(table="loom.j"), v.FACTS.table, F.table
class Kind(NamedTuple):
    copy: v.Copy
    scope: str
def kinded(t):
    return t.kind.copy._replace(table="loom.k")
"""
# A file that reaches a record through a field of a class it does not name.
_RECORD_UNNAMED = """
def planned(plan):
    return plan.copy._replace(table="loom.l")
"""


def test_a_record_built_outside_its_module_level_names_fails_the_census() -> None:
    """The census reads a record parameter's tables from the records its module holds
    (`vars(module)`), so every other build of the class fails it, wherever it is made.
    A copy through a name of no stated type, or through a field of a class the file does
    not name, is not seen."""
    own = "server/memory/store/vector_copy.py"
    built = _builds_in(own, ast.parse(_RECORD_MODULE), _RECORDS, "Copy", {"FACTS", "MORE"})
    assert built == [f"{own}:7", f"{own}:9"]
    rel = "server/memory/app/copies.py"
    tree = ast.parse(_RECORD_CALLERS)
    fields = _record_fields(rel, tree, _RECORDS, "Copy")
    assert fields == {"Kind": {"copy"}}
    built = _builds_in(rel, tree, _RECORDS, "Copy", {"FACTS"}, fields["Kind"])
    assert built == [f"{rel}:{line}" for line in (6, 7, 8, 9, 11, 18)]
    unnamed = ast.parse(_RECORD_UNNAMED)
    assert _builds_in("server/memory/app/plans.py", unnamed, _RECORDS, "Copy", {"FACTS"}) == []


_FOLLOWED = """
def _read(sql, table):
    return vector_search_settings(limit=1, table=table)

def a():
    return _read("q", "loom.a")

def b():
    return _read("q", table="loom.b")
"""


def _followed(
    source: str, name: str = "_read", rel: str = "server/memory/store/vector_copy.py"
) -> list[tuple[str, str]]:
    """(caller, table) of each call `_arguments` follows `name`'s table parameter to, in
    `source` read as the server file `rel`."""
    tree = ast.parse(source)
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    return [(c.name, ast.unparse(t)) for c, t in _arguments(rel, tree, fn, "table")]


def test_the_census_follows_a_table_parameter_only_to_calls_it_sees() -> None:
    """A private function's table parameter is followed to each call of it in its module,
    by position or by keyword. The census fails where a call could go unseen: the function
    is public, another server file names it, it is handed on uncalled or called outside a
    function; and where a call passes no table."""
    assert _followed(_FOLLOWED) == [("a", "'loom.a'"), ("b", "'loom.b'")]
    refused = {
        "takes its table as a public parameter": (_FOLLOWED.replace("_read", "read"), "read"),
        "hands _read on uncalled": (f"{_FOLLOWED}\ndef c():\n    return run(_read)\n", "_read"),
        "calls _read outside a function": (f"{_FOLLOWED}\nX = _read('q', 'loom.x')\n", "_read"),
        "passes _read no table": (f"{_FOLLOWED}\ndef c():\n    return _read('q')\n", "_read"),
    }
    for refusal, (source, name) in refused.items():
        with pytest.raises(AssertionError, match=refusal):
            _followed(source, name)
    # a name every store module imports from its module
    with pytest.raises(AssertionError, match="is named outside its module"):
        _followed(
            _FOLLOWED.replace("_read", "_default_client"),
            "_default_client",
            "server/core/repo_base.py",
        )


def test_the_copy_conflict_read_is_the_peer_read_s_alone() -> None:
    """`value_rows`, whose scope memory_copy_conflict binds to the one a write's conflict
    read reads (`_built_where`), is called by `_peer_copy_rows` with that scope, and named
    by no other server file."""
    leg = "server/memory/app/retrieval/memory_vector_leg.py"
    assert [f.split(":")[0] for f in _named_elsewhere(_RECORDS, "value_rows")] == [leg]
    assert len(re.findall(r"\bvalue_rows\(", (ROOT / leg).read_text())) == 1
    assert re.search(
        r"value_rows\([^)]*\bscope=PEER_SCOPE,", _function_source(leg, "_peer_copy_rows")
    )


def test_the_mirror_set_read_ranks_only_the_reader_s_sets() -> None:
    """A mirror's set read ranks only the reader's sets, and is sent only while they cover
    at most the fallback share of each mirror: `_ranged` alone builds the read that sends
    it, and the source search alone calls it."""
    sent = _function_source("server/knowledge/store/vector_copy.py", "set_candidates")
    assert "WHERE {' AND '.join(terms)}" in sent
    # At the documents multiplier, as knowledge_copy's probe reads.
    assert "vector_search_settings(limit=count, table=COPY_TABLE)" in sent
    assert 'access_sets.key_ranges(ranges, "set_ranges")' in sent
    term, _bound = access_sets.key_ranges([("mirror", 1)], "set_ranges")
    assert term.startswith("(namespace, set_id) IN {set_ranges:")
    searched = "server/knowledge/app/source_search.py"
    ranged = _function_source(searched, "_ranged")
    assert "if any(r.fallback for r in ranges.values())" in ranged
    callers = _named_elsewhere("server.knowledge.store.vector_copy", "set_candidates")
    assert [f.split(":")[0] for f in callers] == [searched]
    assert [rel for rel, _tree in _server_files(re.compile(r"\b_Ranged\("))] == [searched]
    assert (ROOT / searched).read_text().count("_Ranged(") == 1 and "_Ranged(" in ranged
    assert "copy_repo.set_candidates(" in _function_source(searched, "rows")


def test_every_coded_column_is_ranked_or_says_why_not() -> None:
    ranked = {
        (r.table or code_tables.DEFAULT_TABLE).removeprefix("loom.") + "." + r.column
        for r in vcr.CODED_READS
    }
    coded = {
        f"{table}.{column}" for table, (columns, _) in CODED_TABLES.items() for column in columns
    }
    for name in coded:
        assert (name in ranked) != (name in vcr.UNRANKED), name
    assert set(vcr.UNRANKED) <= coded
    unprobed_only = {
        (s.table or code_tables.DEFAULT_TABLE).removeprefix("loom.") + "." + s.column
        for s in _UNPROBED
    } - ranked
    assert unprobed_only <= set(vcr.UNRANKED)


def test_the_unprobed_entries_hold_their_reasons() -> None:
    leg = _function_source("server/code/app/search/vector.py", "_vector_leg_rows")
    assert "if shortlist_n > 0 and vec_embedder is not embedder:" in leg
    assert "_model_name(vec_embedder)," in leg.split("vector_shortlist_ids(", 1)[1]
    shapes = {
        "fetch_current_state_observation": "OVER (",
        "fetch_entity_summaries": "LIMIT 1 BY",
        "edge_rows": "AND entity_text IN (SELECT entity_text FROM top_ents)",
        "level_nearest": "{LEX_SCORE} = {{level:Float64}}",
        "set_candidates": "terms = [*where, in_ranges, _OF_SOURCES]",
        "shadow_nearest": "shadow_ranges_sql(pairs, (), params, clusters=clusters)",
        "shadow_candidates": "shadow_ranges_sql(pairs, clusters, params)",
    }
    for site in (*vcr.SKIPPED_SHAPES, *vcr.BOUNDED_READS):
        if site.function != "nearest_sql":
            assert shapes[site.function] in _function_source(site.file, site.function), site.name
    # The tie group statement ranks what each of its callers' cut binds.
    groups = {
        "tie_group": "reinterpretAsUInt64({score_sql()}) = {{bits:UInt64}}",
        "keys_tie_group": "{KEYS_MATCHED_N} = {{matched_n:UInt32}}",
        "group_nearest": "reinterpretAsUInt64({score_sql(tokens)}) = {{bits:UInt64}}",
    }
    for function, cut_term in groups.items():
        rel = "server/knowledge/store/" + (
            "chunk_terms" if function == "group_nearest" else "lexical"
        )
        source = _function_source(f"{rel}.py", function)
        assert cut_term in source and re.search(r"\bnearest\(", source), function
    # The audience count scans the chunks under the scope the knowledge scan's statement
    # builds on, at the scan's LIMIT, without the term that leaves withheld copies out.
    # Both hand that scope their `shadows_only`, so the count's pass over the readable
    # shadows alone reads the rows the scan's pass over them reads.
    cut, copied = vcr.SAME_STATEMENT_READS
    scan = _function_source(cut.file, "nearest_rows")
    counted = _function_source(cut.file, cut.function)
    for part in (
        "cosineDistance(embedding, {{q:Array(Float32)}}) AS distance",
        "FROM loom.chunks",
        "ORDER BY distance ASC",
        "LIMIT {{top_k:UInt32}}",
    ):
        assert part in scan and part in counted, part
    # The count reads at full precision where the scan of those namespaces does.
    assert 'limit=int(q.top_k), quantized=False if exact else None, table="loom.chunks"' in counted
    # The cut's scan of the readable shadows and the label count both send that statement;
    # the label count reads the shadows' rows the audience withheld, under the scan's scope
    # and at its LIMIT, at full precision where a brute-force request's scans read so.
    withheld = _function_source(cut.file, "_label_withheld")
    assert "_common_where(q, withheld=True)" in withheld and "q = _with_cut(q)" in withheld
    nearest = _function_source(cut.file, "_nearest_ranked")
    assert "_nearest_keys(q, ch, where, params, exact=q.brute_force)" in nearest
    ranked = _function_source(cut.file, "_ranked_by_vector")
    assert "nearest = functools.partial(_nearest_ranked, ch)" in ranked
    assert '_count_labelled(q, served, "semantic", run, nearest, _distances)' in ranked
    assert "_nearest_keys(q, ch, where, params, exact=exact)" in _function_source(
        cut.file, "_cut_scan"
    )
    for caller, callee in (
        ("_cut_scan", "cut_where"),
        ("cut_where", "_common_where"),
        ("_scan", "_scanned"),
        ("_scanned", "_held_where"),
        ("_held_where", "_common_where"),
    ):
        passed = _passes_shadows_only(cut.file, caller, callee)
        assert passed, f"{caller} does not pass shadows_only to {callee}"
    # A ranking of the copy is the scan's statement on the copy's values, in the scan and
    # in the audience count alike, codes first where the copy's column is coded and at full
    # precision where the scan reads so.
    ranked = _function_source(copied.file, copied.function)
    assert "limit=limit, quantized=False if exact else None, table=COPY_TABLE" in ranked
    assert re.search(r"\bcopy_repo\.ranked\b", _function_source(cut.file, "_nearest_in_copy"))
    for function in ("nearest_rows", "_cut_scan"):
        assert "_nearest_in_copy(" in _function_source(cut.file, function), function
    statement = _function_source("server/knowledge/store/lexical.py", "ranked_sql")
    for part in (
        "cosineDistance(embedding, {{q:Array(Float32)}}) AS distance",
        "ORDER BY distance ASC LIMIT {limit}",
    ):
        assert part in statement, part


def _definitions(rel: str) -> tuple[str, dict[str, ast.AST]]:
    """A file's comment-stripped text and its definitions by name: functions at any depth
    and module-level assignments."""
    text = _read(rel)
    tree = ast.parse(text)
    found: dict[str, ast.AST] = {n.name: n for n in ast.walk(tree) if isinstance(n, _Function)}
    for n in tree.body:
        targets = n.targets if isinstance(n, ast.Assign) else []
        targets = [n.target] if isinstance(n, ast.AnnAssign) else targets
        found |= {t.id: n for t in targets if isinstance(t, ast.Name)}
    return text, found


def _source_with_references(rel: str, name: str) -> str:
    """The definition `name` in `rel`, with every definition of that file it names, and
    theirs: the text a statement built there can be made of."""
    text, defs = _definitions(rel)
    seen, todo, parts = {name}, [defs[name]], []
    while todo:
        node = todo.pop()
        parts.append(ast.get_source_segment(text, node) or "")
        for ref in ast.walk(node):
            used = ref.id if isinstance(ref, ast.Name) else getattr(ref, "attr", None)
            if used in defs and used not in seen:
                seen.add(used)
                todo.append(defs[used])
    return "\n".join(parts)


def _built_where() -> dict[str, str]:
    """The WHERE of a site whose text picks its operator at run time, or that binds what
    its one caller always passes, as built."""
    from server.knowledge.app.search import HybridSearchQuery, _common_where
    from server.memory.app.retrieval.memory_vector_leg import PEER_SCOPE
    from server.memory.store.vector_copy import FACT_VALUES

    knowledge = HybridSearchQuery("o", ("n",), "m", [0.1], 5)
    # the scope of the conflict read, `value_rows`' one caller
    # (test_the_copy_conflict_read_is_the_peer_read_s_alone)
    return {
        "knowledge_scan": " AND ".join(asyncio.run(_common_where(knowledge))[0]),
        "memory_copy_conflict": FACT_VALUES.replace("{scope:String}", f"'{PEER_SCOPE}'"),
    }


def test_each_read_filter_binds_only_the_scope_and_holds_the_sites_predicates() -> None:
    """Each predicate is in the site's function, what it names, or the helpers its entry
    says it takes predicates from: a predicate the site dropped fails here."""
    allowed = {"{org:String}", "{ns:String}", "{model:String}", "{dim:UInt16}"}
    built = _built_where()
    for read in vcr.CODED_READS:
        assert set(re.findall(r"\{[^{}]+\}", read.read_filter)) <= allowed, read.name
        sites = [(read.file, read.function), *(f.split(":") for f in read.filter_from)]
        sources = _canonical(
            "\n".join(_source_with_references(rel, name) for rel, name in sites)
            + built.get(read.name, "")
        )
        parts = vcr.conjuncts(read.read_filter)
        assert parts[:2] == [
            f"{read.alias + '.' if read.alias else ''}org = {{org:String}}",
            f"{read.alias + '.' if read.alias else ''}namespace = {{ns:String}}",
        ], read.name
        # a key the site's caller drops from the rows is left out by the probe alone
        excluded = [read.self_excluded] if read.self_excluded and not read.self_dropped_by else []
        for part in [*parts[2:], *excluded]:
            assert _canonical(part) in sources, (read.name, part)


def test_the_self_excluded_reads_are_the_ones_on_their_own_rows() -> None:
    assert {r.name for r in vcr.CODED_READS if r.self_excluded} == {
        "memory_set_peer_scan",
        "conflict_resolver_nearest",
        "memory_copy_conflict",
    }
    assert all(
        r.table in ("loom.memory_embeddings", "loom.memory_ivf") and not r.alias
        for r in vcr.CODED_READS
        if r.self_excluded
    )
    # A caller that drops the write's key from the rows drops it by the key alone, as
    # the probe's term leaves it out.
    for read in (r for r in vcr.CODED_READS if r.self_dropped_by):
        rel, function = read.self_dropped_by.split(":")
        assert 'r["memory_key"] in skipped' in _function_source(rel, function), read.name
        assert read.self_excluded == "memory_key != {self_key:String}", read.name


def _function_source(rel: str, name: str) -> str:
    text, defs = _definitions(rel)
    return ast.get_source_segment(text, defs[name]) or ""


def _passes_shadows_only(rel: str, caller: str, callee: str) -> bool:
    """Whether `caller` in `rel` takes a keyword-only `shadows_only` it never rebinds and
    calls `callee`, each call with that `shadows_only` as the keyword of that name. A call
    in a function nested in `caller` is not its own, as for `_calls`."""
    fn = _definitions(rel)[1][caller]
    assert isinstance(fn, _Function), caller
    own = _own_nodes(fn)
    calls = [
        n
        for n in own
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == callee
    ]
    rebound = any(
        isinstance(n, ast.Name) and n.id == "shadows_only" and isinstance(n.ctx, ast.Store)
        for n in own
    )
    return (
        "shadows_only" in {a.arg for a in fn.args.kwonlyargs}
        and not rebound
        and bool(calls)
        and all(
            any(
                k.arg == "shadows_only" and isinstance(k.value, ast.Name) and k.value.id == k.arg
                for k in call.keywords
            )
            for call in calls
        )
    )


# -- the LIMIT each read binds at its op's default -------------------------------------


class _Capture:
    """A client that records each statement and its parameters and returns no row."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sent.append(dict(params or {}))
        self.sql.append(sql)
        return []


def _limit(name: str) -> int:
    return _entry(name).limit


def test_the_memory_leg_limits_are_the_ones_the_sites_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.retrieval import chunks, fact_sql
    from server.memory.app.retrieval.fact_rank import _FactRankTerms
    from server.memory.domain.search_types import SearchQuery

    top_k = MemorySearchInput.model_fields["top_k"].default

    async def codes(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(fact_sql, "fact_codes_first", codes)
    q = SearchQuery(
        org="o",
        namespace="n",
        agent="*",
        query_vec=[0.1],
        embedding_model="m",
        top_k=top_k,
        scope="private",
    )
    # The leg's own terms record, every expression a constant: a field the leg reads is
    # one the record has.
    zero = "0"
    terms = _FactRankTerms(
        entity_boost_expr=zero,
        tag_boost_expr=zero,
        category_boost_expr=zero,
        demote_expr=zero,
        conflicted_demote_expr=zero,
        sensitivity_demote_expr=zero,
        reinforcement_boost_expr=zero,
        lexical_score_expr=zero,
        recency_boost_expr=zero,
        chronological_boost_expr=zero,
        temporal_anchor_boost_expr=zero,
        preference_boost_expr=zero,
        rank_score_expr=zero,
        prior_group_select=zero,
    )
    params: dict[str, Any] = {}
    asyncio.run(fact_sql._fact_leg_sql(q, None, [], params, terms, False))  # type: ignore[arg-type]
    assert params["internal_limit"] == _limit("fact_leg")

    sent: list[dict[str, Any]] = []

    async def capture(ch: Any, sql: str, params: dict[str, Any]) -> list[Any]:
        sent.append(params)
        return []

    monkeypatch.setattr(chunks, "_chunk_query", capture)
    asyncio.run(chunks._search_memory_chunks(None, q, {"q": [0.1]}))  # type: ignore[arg-type]
    assert sent[0]["chunk_limit"] == _limit("memory_chunk_leg")

    from server.core.past_time import Instants
    from server.memory.app.search import past_time

    asked = MemorySearchInput(org="o", namespace="n", query="q")
    at_record = Instants(clock=None, record_ns=1)  # type: ignore[arg-type]
    assert past_time._leg_limit(asked, at_record) == _limit("past_time_vector_leg")

    import server.core.ch as ch_mod
    from server.memory.app.search.anchor_pool import _run_anchor_pool

    pool = _Capture()
    monkeypatch.setattr(ch_mod, "get_client", lambda: pool)
    anchored = SimpleNamespace(
        input=SimpleNamespace(
            org="o",
            namespace="n",
            agent="*",
            run_id="",
            tags=[],
            tags_soft=False,
            include_duplicates=None,
            top_k=top_k,
        ),
        all_hits=[],
        actual_work={},
        namespaces=["n"],
        effective_entity_filter=["e1"],
        entity_filter_by_ns={},
        resolved_dates=[],
        query_vec=[0.1],
        embedder=SimpleNamespace(model_name="m"),
        type_scope=None,
    )
    asyncio.run(_run_anchor_pool(anchored))
    assert pool.sent[0]["limit"] == _limit("anchor_pool")

    from server.memory.app.retrieval import summaries

    ch = _Capture()
    asyncio.run(
        summaries.fetch_session_summaries(
            ch,
            org="o",
            namespace="n",
            agent="*",
            user_id=None,
            query_vec=[0.1],
            embedding_model="m",
            session_id=None,
            session_ids=[],
        )
    )
    assert ch.sent[0]["lim"] == _limit("session_summary_leg")
    assert "LIMIT 3\n" in _function_source(
        "server/memory/app/retrieval/derived.py", "_resolve_operand_event_date"
    )
    assert _limit("derived_date_seed") == 3


def test_the_conflict_read_limits_are_the_ones_the_sites_bind() -> None:
    from server.memory.app import conflicts
    from server.memory.domain import fact_scope
    from server.memory.store import conflict_resolver

    ch = _Capture()
    params = {"org": "o", "ns": "n", "max_dist": 0.5}
    asyncio.run(conflicts.nearest_peer_rows(ch, params, write_scope=fact_scope.EVERYWHERE_KEY))
    assert ch.sent[0]["k"] == _limit("memory_set_peer_scan")

    ch = _Capture()
    row = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "memory_key": "k",
        "memory_type": "fact",
        "embedding": [0.1],
        "embedding_model": "m",
    }
    limit = int(settings.memory_conflict_resolver_max_peers)  # the resolver's limit
    asyncio.run(conflict_resolver.cluster_peers(row, floor=0.5, limit=limit, ch=ch))  # type: ignore[arg-type]
    assert ch.sent[0]["lim"] == _limit("conflict_resolver_nearest")


_COPY_READS = ("memory_copy", "memory_chunk_copy", "memory_copy_conflict")


def _copy_reads() -> tuple[dict[str, vcr.Read], dict[str, str]]:
    """The memory copies' reads `served_reads` gives under the settings in force, and why
    each one it leaves out is not sent."""
    probe = vcr.Probe(FakeCH(), vcr.parse(["--cache-model", CACHE]))
    reads = {r.name: r for r in probe.served_reads() if r.name in _COPY_READS}
    return reads, probe.unsent


@pytest.mark.parametrize("generation", [None, 10, 80])
def test_the_copy_reads_send_the_served_limits_and_multipliers(
    monkeypatch: pytest.MonkeyPatch, generation: int | None
) -> None:
    """With codes first on, a search's fact and chunk reads of the copies and a write's
    conflict read bind the LIMIT `served_reads` gives each, at its entry's at the defaults,
    and send the shortlist of the multiplier the probe reads at: with no generation, and
    with one whose check settled on a lower multiplier. One that settled on a higher one is
    sent at that one. The conflict read is sent only through a generation's clusters."""
    from server.core import instances
    from server.core.vectors import search_settings
    from server.core.vectors.index import copy_routers, ivf
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app.retrieval import memory_vector_leg as leg
    from server.memory.domain.search_types import SearchQuery
    from server.memory.store import vector_copy

    async def fleet_at(_migration: str) -> bool:
        return True

    async def centroids(*_: Any) -> SimpleNamespace | None:
        if generation is None:
            return None
        return SimpleNamespace(probes=1, codes_multiplier=generation)

    ch = _Capture()
    monkeypatch.setattr(search_settings, "codes_first_applies", lambda **_: True)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at)
    monkeypatch.setattr(copy_routers, "centroids", centroids)
    monkeypatch.setattr(ivf, "probe_ids", lambda *_: ([1, 2], None))
    monkeypatch.setattr(vector_copy, "_default_client", lambda: ch)
    q = SearchQuery(
        org=f"o-{uuid4().hex}",
        namespace="n",
        agent="*",
        query_vec=[0.1],
        embedding_model="m",
        top_k=MemorySearchInput.model_fields["top_k"].default,
        scope="private",
    )
    asyncio.run(leg._clustered(q, [], {}, "codes_first", None))  # type: ignore[arg-type]
    asyncio.run(leg._chunk_clustered(q, _limit("memory_chunk_leg"), None))  # type: ignore[arg-type]
    asyncio.run(
        leg.peer_keys(
            q.org,
            q.namespace,
            "ivf",
            model="m",
            vector=[0.1],
            limit=int(settings.memory_conflict_candidates_max),
            read_scope=WHOLE_NAMESPACE,
            skipped=(),
        )
    )
    served, _ = _copy_reads()
    sent = [served["memory_copy"], served["memory_chunk_copy"]]
    if generation is not None:
        sent.append(served["memory_copy_conflict"])
    assert [p["c"] for p in ch.sent] == [r.limit for r in sent] == [_limit(r.name) for r in sent]
    for sql, read in zip(ch.sql, sent, strict=True):
        probed = getattr(settings, read.multiplier)
        multiplier = probed if generation is None or generation < probed else generation
        shortlist = shortlist_multiplier(read.limit, multiplier)
        assert f"vector_search_index_fetch_multiplier = {shortlist}" in sql


@pytest.mark.parametrize(
    ("ceiling", "limits", "unsent"),
    [
        (1000, {"memory_copy": 960, "memory_chunk_copy": 240, "memory_copy_conflict": 100}, {}),
        (
            100,
            {"memory_chunk_copy": 100, "memory_copy_conflict": 100},
            {"memory_copy": "fact_leg's 60 rows pass half vector_index_candidate_ceiling 100"},
        ),
    ],
)
def test_the_copy_reads_follow_the_candidate_ceiling(
    monkeypatch: pytest.MonkeyPatch, ceiling: int, limits: dict[str, int], unsent: dict[str, str]
) -> None:
    """A copy read binds the candidates the server asks for under the ceiling in force,
    and one the server would not send is named with the reason instead."""
    monkeypatch.setattr(settings, "vector_index_candidate_ceiling", ceiling)
    served, why = _copy_reads()
    assert {name: r.limit for name, r in served.items()} == limits and why == unsent


def test_the_knowledge_code_and_tracker_limits_are_the_ones_the_sites_bind() -> None:
    from server.code.app import answers_cache
    from server.code.app.search import cards, state
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.knowledge.api.models_conversations import ConversationSearchInput
    from server.knowledge.app import conversation_search, knowledge_search, session_search
    from server.tracker.store.embed import TrackerEmbedRepo
    from tests.unit.session_reach_fakes import everyone

    assert knowledge_search.default_vector_leg_rows("o", "n") == _limit("knowledge_scan")
    # the copy read asks for the keys its keyed read takes (`vector_index_read`)
    rows = knowledge_search.default_vector_leg_rows("o", "n") + CANDIDATE_SPARE_KEYS
    assert rows == _limit("knowledge_copy")

    ch = _Capture()
    asked = conversation_search.ConversationVectorQuery(
        org="o",
        namespace="n",
        agent="*",
        embedding_model="m",
        query_vec=[0.1],
        top_k=session_search.leg_window(ConversationSearchInput.model_fields["top_k"].default),
        scope=WHOLE_NAMESPACE,
        reach=everyone("n"),
    )
    asyncio.run(conversation_search.vector_search(asked, ch=ch))
    assert ch.sent[0]["lim"] == _limit("conversation_search")

    # the pool each code leg passes with the card leg on
    assert cards._card_leg_pool(True) == _limit("code_cards")
    assert state._POOL == _limit("code_chunks")  # the chunk leg's pool
    assert answers_cache._CANDIDATES == _limit("code_answer_cache")

    ch = _Capture()
    asyncio.run(TrackerEmbedRepo(ch).nearest("o", "n", vector=[0.1], dim=1))  # type: ignore[arg-type]
    assert ch.sent[0]["limit"] == _limit("tracker_embed")


# -- on a real state table -----------------------------------------------------------


def _with_build(rows: list[dict[str, Any]], **changed: str) -> list[dict[str, Any]]:
    return [r | changed if r["slot"].startswith(vi.BUILD) else r for r in rows]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_copy_reads_served_in_reads_the_state_as_the_server_does(tmp_path: Path) -> None:
    """Each memory copy read's `served_in`, run on the state table, holds for the
    namespaces the server's own reading of their newest rows sends the read: copies routed
    by centroids, copies read whole, a build still clustering, a graph's build, a
    generation a newer row emptied, and a namespace with no state."""
    older = [
        *_serving_rows("o1", "routed", generation="2:t"),
        *_serving_rows("o1", "whole", generation=""),
        *_with_build(_serving_rows("o1", "building", generation="1:t"), value=vi.CLUSTERING),
        *_with_build(
            _serving_rows("o1", "graph", generation="1:t"),
            detail=json.dumps({"method": vi.HNSW, "reset": 0}),
        ),
        *_serving_rows("o1", "emptied", generation="3:t"),
    ]
    newer = [
        r
        for r in _serving_rows("o1", "emptied", generation="")
        if r["slot"].startswith("generation")
    ]

    def inserted(rows: list[dict[str, Any]], second: int) -> str:
        values = ", ".join(
            f"('{r['org']}', '{r['namespace']}', '{r['slot']}', '{r['value']}', "
            f"'{r['detail']}', toDateTime64({second}, 3, 'UTC'))"
            for r in rows
        )
        return (
            f"INSERT INTO {MEMORY_INDEX.state_table} "
            f"(org, namespace, slot, value, detail, written_at) VALUES {values}"
        )

    setup = [
        clickhouse_local.ddl(MEMORY_INDEX.state_table.removeprefix("loom.")),
        inserted(older, 1),
        inserted(newer, 2),
    ]
    clickhouse_local.run(setup, "SELECT 1", path=tmp_path)
    newest = {(r["namespace"], r["slot"]): r for r in [*older, *newer]}
    namespaces = ["building", "emptied", "graph", "none", "routed", "whole"]
    served = {
        "memory_copy": ["emptied", "routed", "whole"],
        "memory_chunk_copy": ["emptied", "routed", "whole"],
        "memory_copy_conflict": ["routed"],
    }
    for name in _COPY_READS:
        read = _entry(name)
        found = clickhouse_local.run(
            [],
            "SELECT namespace FROM (SELECT 'o1' AS org, "
            "arrayJoin({ns:Array(String)}) AS namespace) "
            f"WHERE {read.served_in} ORDER BY namespace",
            {"ns": namespaces},
            path=tmp_path,
        )
        expected = [
            ns
            for ns in namespaces
            if _copy_serves(list(newest.values()), read.table, read.read_filter, "o1", ns)
        ]
        assert [r["namespace"] for r in found] == expected == served[name], name


# -- on a real coded table -----------------------------------------------------------

DIM = 64


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_probes_on_a_coded_table(tmp_path: Path) -> None:
    """26,000 synthetic rows in one namespace, 10 noisy cached queries and one equal to a
    stored row: the stored one is skipped and every other probe counts. The peer scan
    takes its queries from the rows, its own left out, and counts every probe."""
    ddl = clickhouse_local.ddl("memory_embeddings").replace("3072", str(DIM))
    vec = f"arrayMap(i -> toFloat32(sin(number * 7.1 + i * 1.3)), range({DIM}))"
    setup = [
        "SET enable_quantized_codec = 1",
        ddl,
        clickhouse_local.ddl("embedding_cache"),
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, scope, embedding_model, embedding_dim, embedding, memory_key_embedding, "
        "version) "
        f"SELECT 'o1', 'n1', 'a', '-', '-', toString(number), 'private', 'm', {DIM}, "
        f"{vec}, {vec}, 1 FROM numbers(26000)",
        "INSERT INTO loom.embedding_cache (model, key, dim, embedding, org) "
        f"SELECT 'cache', toString(number), {DIM}, "
        f"arrayMap(i -> toFloat32(sin(number * 3.3 + i * 0.7) + 0.05 * cos(i * number)), range({DIM})), 'o1' "
        "FROM numbers(10)",
        # a query equal to a stored row
        "INSERT INTO loom.embedding_cache (model, key, dim, embedding, org) "
        f"SELECT 'cache', 'stored', {DIM}, embedding, 'o1' FROM loom.memory_embeddings "
        "WHERE memory_key = '7'",
    ]
    clickhouse_local.run(setup, "SELECT 1", path=tmp_path)

    class Local:
        def query(self, sql: str, parameters: Any = None, settings: Any = None) -> _Result:
            pre = [f"SET {k} = {v}" for k, v in (settings or {}).items()]
            rows = clickhouse_local.run(pre, sql, parameters, path=tmp_path)
            cols = list(rows[0]) if rows else []
            return _Result(cols, [tuple(r.values()) for r in rows])

    args = vcr.parse(["--cache-model", "cache", "--read", "fact_leg"])
    probe = vcr.Probe(Local(), args)
    probe.rows_label, probe.dim = "m", DIM
    read = _entry("fact_leg")
    table = "loom.memory_embeddings"
    # the cell-wide statements run on the same table
    (read_set,) = probe.read_sets(read, table)
    assert (read_set.org, read_set.namespace, read_set.rows) == ("o1", "n1", 26_000)
    probe.check_label_mismatch(read, table)
    probe.read_codecs()
    assert probe.codec_of(table, "embedding")
    assert probe.state(read, table, probe._bound(read, "o1", "n1")) == (26_000, 0)
    probe.probe(read, table, read_set, 3.0)
    assert read_set.skipped == {"a stored row's own vector": 1}
    assert len(read_set.recalls) == 10
    assert all(0.0 <= r <= 1.0 for r in read_set.recalls)

    peers = _entry("memory_set_peer_scan")
    (peer_set,) = probe.read_sets(peers, table)
    probe.probe(peers, table, peer_set, 3.0)
    assert peer_set.skipped == {} and len(peer_set.recalls) == vcr.PROBES

    sql = probe.statement(read, table)
    q = (
        Local()
        .query("SELECT embedding FROM loom.embedding_cache WHERE key = '1'")
        .result_rows[0][0]
    )
    params = {**probe._bound(read, "o1", "n1"), "q": q}
    exact = [float(r[0]) for r in Local().query(sql, params, vcr.EXACT_SETTINGS).result_rows]
    assert len(exact) == read.limit and vcr.distance_recall(exact, exact) == 1.0
