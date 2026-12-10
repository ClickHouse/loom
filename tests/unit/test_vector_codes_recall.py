"""scripts/ops/vector_codes_recall.py: the probe that measures codes-first recall per read
on a cell's own data, the settings it reads under, and the census that keeps its read
list equal to the codes-first reads under server/."""

from __future__ import annotations

import ast
import asyncio
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from scripts.ops import vector_codes_recall as vcr
from server.core import runtime_overrides, secrets_at_rest, settings_overrides
from server.core.embedding_space import fingerprint
from server.core.schema.vector_codec_ddl import CODED_TABLES
from server.core.vectors import code_tables, quantized_setting
from server.insights.api.models_provider_setup import ProviderSetupInput
from server.insights.app import provider_runtime
from server.insights.app.provider_credentials import seal_configuration
from server.insights.domain.provider_rebuild import REBUILD_TABLES
from server.insights.domain.provider_rebuild_manifest import RebuildManifest, RebuildTablePlan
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
        self.replicas = (1, 1)
        self.labels: list[tuple[str, int, int]] = [(CACHE, dim, 100)]
        self.codecs = {
            (t, c): f"CODEC(Quantized('rabitq', {dim}, 0))"
            for t, (cols, _) in CODED_TABLES.items()
            for c in cols
        }
        self.patches: Any = lambda: 0
        self.sets: dict[str, list[tuple[str, str, int]]] = {}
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
        if "clusterAllReplicas" in sql:
            return _Result(["replicas", "with_setting"], [self.replicas])
        if "GROUP BY model, dim" in sql:
            return _Result(["model", "dim", "n"], list(self.labels))
        if "FROM loom.embedding_cache WHERE org" in sql:
            got = self.vectors.get(params["org"], [[float(i + 1)] for i in range(40)])
            return _Result(["embedding"], [(v,) for v in got][: params["n"]])
        if "compression_codec" in sql:
            patches = self.patches()
            rows = [(t, c, codec, patches) for (t, c), codec in self.codecs.items()]
            return _Result(["table", "name", "compression_codec", "patch_parts"], rows)
        table = re.search(r"FROM (loom\.\w+)", sql).group(1)  # type: ignore[union-attr]
        if "groupUniqArray" in sql:
            return _Result(
                ["org", "namespace", "served", "n", "labels"], self.mismatch.get(table, [])
            )
        if "GROUP BY o, ns" in sql:
            sets = [s for s in self.sets.get(table, []) if s[2] >= params["counting"]]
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
    for name, value in (("_applied", {}), ("_started_with", {}), ("_derived", set())):
        monkeypatch.setattr(settings_overrides, name, value)
    monkeypatch.setattr(settings_overrides, "_adopted", settings_overrides._adopted)
    monkeypatch.setattr(quantized_setting, "_quantized_codes_supported", None)
    monkeypatch.setattr(runtime_overrides, "load", _snapshot({}))
    monkeypatch.setattr(
        secrets_at_rest.settings, "jwt_secret", "a-test-signing-secret-of-40-chars-x"
    )
    code_tables.reset()
    yield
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


def test_reads_state_their_codes_setting_without_the_boot_probe(
    capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def every_replica(ch: Any) -> bool:
        return True  # the precondition holds; the module global stays unset

    quantized_setting.set_quantized_codes_supported(None)
    monkeypatch.setattr(quantized_setting, "probe_vector_search_settings", every_replica)
    ch = FakeCH()
    counting(ch)
    rc, _ = run(ch, "--read", "fact_leg", capsys=capsys)
    assert rc == 0 and quantized_setting.quantized_codes_state() is None
    coded, exact = ch.probes(1), ch.probes(0)
    assert len(coded) == len(exact) == vcr.PROBES
    assert coded[0][2] == {
        "vector_search_use_quantized_codes": 1,
        "vector_search_index_fetch_multiplier": 3.0,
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


def test_each_statement_orders_by_a_bare_distance_with_final_as_the_read_reads(capsys: Any) -> None:
    ch = FakeCH()
    for read in vcr.CODED_READS:
        counting(ch, read.table_for("fake-ngram-3072"))
    run(ch, capsys=capsys)
    for read in vcr.CODED_READS:
        table = read.table_for("fake-ngram-3072")
        alias = f" AS {read.alias}" if read.alias else ""
        head = f"FROM {table}{alias}{' FINAL' if read.final else ''} WHERE {read.read_filter} ORDER BY "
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
    monkeypatch.setattr(provider_runtime, "_refused", "")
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
    counting(ch, "loom.entity_vectors")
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
    with pytest.raises(SystemExit):
        vcr.parse(["--rows-model", "x"])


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
        runtime_overrides, "load", _snapshot({"memory_search_fact_codes_fetch_multiplier": 5.0})
    )
    monkeypatch.setattr(settings, "code_search_cards_fetch_multiplier", 12.0)
    ch = FakeCH()
    counting(ch)
    counting(ch, "loom.code_summaries")
    try:
        rc, out = run(ch, capsys=capsys)
    finally:
        settings_overrides.adopt({})
    found = lines(out)
    for name in ("fact_leg", "past_time_vector_leg"):
        assert found[name]["multiplier"] == 5.0 and found[name]["multiplier_source"] == "override"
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
    assert fact["multiplier"] == 3.0 and fact["multiplier_source"] == "default"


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
        p["org"] for sql, p, _ in ch.calls if "FROM loom.embedding_cache WHERE org" in sql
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


def test_a_plain_column_is_reported_and_does_not_block(capsys: Any) -> None:
    ch = FakeCH()
    del ch.codecs[("chunks", "embedding")]
    counting(ch)
    counting(ch, "loom.chunks")
    rc, out = run(ch, capsys=capsys)
    assert lines(out)["knowledge_scan"]["verdict"] == "PLAIN"
    assert not any("loom.chunks" in sql for sql, _, _ in ch.calls if "round(" in sql)
    assert rc == 0


def test_a_replica_without_the_codes_setting_exits_2(capsys: Any) -> None:
    ch = FakeCH()
    ch.replicas = (3, 2)
    counting(ch)
    rc, out = run(ch, capsys=capsys)
    assert rc == 2 and "vector_search_use_quantized_codes" in out
    assert not any("cosineDistance" in c[0] for c in ch.calls)


def test_a_codec_of_another_width_exits_2(capsys: Any) -> None:
    ch = FakeCH()
    ch.codecs[("memory_embeddings", "embedding")] = "CODEC(Quantized('rabitq', 1536, 0))"
    counting(ch)
    rc, out = run(ch, "--read", "fact_leg", capsys=capsys)
    assert rc == 2 and "coded at width 1536" in out


# -- the ceiling ---------------------------------------------------------------------


def _passed(rows: int) -> vcr.ReadSet:
    return vcr.ReadSet("o", "n", rows, recalls=[1.0] * vcr.PROBES)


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


# -- the census ----------------------------------------------------------------------


def _canonical(text: str) -> str:
    """Text with its whitespace and braces gone: a bound `{org:String}` and an f-string's
    `{{org:String}}` read alike."""
    return re.sub(r"[\s{}]", "", text)


def _calls() -> list[tuple[str, str, str, str, str]]:
    """(file, enclosing function, resolution, table, column) of each call."""
    found = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel == "server/core/vectors/search_settings.py":
            continue
        tree = ast.parse(path.read_text())
        constants = {
            t.id: n.value.value
            for n in tree.body
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
            for t in n.targets
            if isinstance(t, ast.Name)
        }
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            nested = {
                id(n)
                for inner in ast.walk(fn)
                if inner is not fn and isinstance(inner, ast.FunctionDef | ast.AsyncFunctionDef)
                for n in ast.walk(inner)
            }
            locals_ = {
                t.id: n.value
                for n in ast.walk(fn)
                if isinstance(n, ast.Assign)
                for t in n.targets
                if isinstance(t, ast.Name)
            }
            for call in ast.walk(fn):
                if id(call) in nested or not isinstance(call, ast.Call):
                    continue
                if not (
                    isinstance(call.func, ast.Name) and call.func.id == "vector_search_settings"
                ):
                    continue
                kw = {k.arg: k.value for k in call.keywords}
                column = kw["column"].value if "column" in kw else "embedding"  # type: ignore[attr-defined]
                table = kw.get("table")
                if table is None:
                    found.append((rel, fn.name, "stated", "", column))
                elif isinstance(table, ast.Constant):
                    found.append((rel, fn.name, "literal", str(table.value), column))
                elif isinstance(table, ast.Name) and table.id in constants:
                    found.append(
                        (rel, fn.name, "module constant", str(constants[table.id]), column)
                    )
                else:
                    bound = locals_[table.id]  # type: ignore[attr-defined]
                    assert isinstance(bound, ast.Call) and bound.func.id == "code_vector_table"  # type: ignore[attr-defined]
                    found.append((rel, fn.name, "code_vector_table", "", column))
    return found


def _site_key(site: vcr.Site) -> tuple[str, str, str, str, str]:
    table = site.table if site.resolved in ("literal", "module constant") else ""
    return (site.file, site.function, site.resolved, table, site.column)


def test_every_codes_first_call_has_exactly_one_entry() -> None:
    sites = [*vcr.CODED_READS, *vcr.SECOND_LABEL_READS, *vcr.SKIPPED_SHAPES]
    keys = [_site_key(s) for s in sites]
    assert len(set(keys)) == len(keys)
    calls = _calls()
    assert sorted(calls) == sorted(keys)
    assert len({s.name for s in sites}) == len(sites)


def test_the_unprobed_entries_hold_their_reasons() -> None:
    from server.code.app.search import vector

    src = ast.get_source_segment(
        (ROOT / "server/code/app/search/vector.py").read_text(),
        next(
            n
            for n in ast.walk(ast.parse((ROOT / "server/code/app/search/vector.py").read_text()))
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "_vector_leg_rows"
        ),
    )
    assert vector is not None and src is not None
    assert "if shortlist_n > 0 and vec_embedder is not embedder:" in src
    assert "_model_name(vec_embedder)," in src.split("vector_shortlist_ids(", 1)[1]
    shapes = {"fetch_current_state_observation": "OVER (", "fetch_entity_summaries": "LIMIT 1 BY"}
    for site in vcr.SKIPPED_SHAPES:
        assert shapes[site.function] in _function_source(site.file, site.function), site.name


def _function_source(rel: str, name: str) -> str:
    text = _read(rel)
    tree = ast.parse(text)
    fn = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name
    )
    return ast.get_source_segment(text, fn) or ""


def test_every_coded_column_is_ranked_or_says_why_not() -> None:
    ranked = {
        (r.table or code_tables.DEFAULT_TABLE).removeprefix("loom.") + "." + r.column
        for r in vcr.CODED_READS
    }
    for table, (columns, _) in CODED_TABLES.items():
        for column in columns:
            name = f"{table}.{column}"
            assert (name in ranked) != (name in vcr.UNRANKED), name
    skipped_only = {
        f"{s.table.removeprefix('loom.')}.{s.column}" for s in vcr.SKIPPED_SHAPES
    } - ranked
    assert skipped_only <= set(vcr.UNRANKED)


def test_each_read_filter_binds_only_the_scope_and_holds_the_sites_predicates() -> None:
    allowed = {"{org:String}", "{ns:String}", "{model:String}", "{dim:UInt16}"}
    for read in vcr.CODED_READS:
        assert set(re.findall(r"\{[^{}]+\}", read.read_filter)) <= allowed, read.name
        sources = _canonical("\n".join(_read(f) for f in (read.file, *read.filter_files)))
        parts = vcr.conjuncts(read.read_filter)
        assert parts[:2] == [
            f"{read.alias + '.' if read.alias else ''}org = {{org:String}}",
            f"{read.alias + '.' if read.alias else ''}namespace = {{ns:String}}",
        ], read.name
        for part in parts[2:]:
            assert _canonical(part) in sources, (read.name, part)


def test_the_default_limits_are_the_ones_the_sites_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import conflicts
    from server.memory.app.retrieval import chunks, fact_sql

    top_k = MemorySearchInput.model_fields["top_k"].default
    assert conflicts._PEER_FIRST_K == _entry("memory_set_peer_scan").limit

    async def no_key_axis(*_: Any, **__: Any) -> str:
        return "cosineDistance(e.embedding, {q:Array(Float32)})"

    async def codes(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(fact_sql, "_fact_distance_expr", no_key_axis)
    monkeypatch.setattr(fact_sql, "fact_codes_first", codes)
    from server.memory.domain.search_types import SearchQuery

    q = SearchQuery(
        org="o",
        namespace="n",
        agent="*",
        query_vec=[0.1],
        embedding_model="m",
        top_k=top_k,
        scope="private",
    )
    terms = type(
        "T",
        (),
        {
            k: "0"
            for k in (
                "entity_boost_expr",
                "lexical_score_expr",
                "preference_boost_expr",
                "reinforcement_boost_expr",
                "tag_boost_expr",
                "category_boost_expr",
                "prior_group_select",
                "rank_score_expr",
            )
        },
    )()
    params: dict[str, Any] = {}
    asyncio.run(fact_sql._fact_leg_sql(q, None, [], params, terms))  # type: ignore[arg-type]
    assert params["internal_limit"] == _entry("fact_leg").limit

    sent: list[dict[str, Any]] = []

    async def capture(ch: Any, sql: str, params: dict[str, Any]) -> list[Any]:
        sent.append(params)
        return []

    monkeypatch.setattr(chunks, "_chunk_query", capture)
    asyncio.run(chunks._search_memory_chunks(None, q, {"q": [0.1]}))  # type: ignore[arg-type]
    assert sent[0]["chunk_limit"] == _entry("memory_chunk_leg").limit


# -- the rebuild tool shares the scoring ---------------------------------------------


def test_the_rebuild_gate_scores_through_distance_recall() -> None:
    from scripts.ops import vector_codec_rebuild as rebuild

    assert rebuild.twin_read("embedding", "[1]", 10.0)[1] == vcr.coded_settings(10.0)
    src = (ROOT / "scripts/ops/vector_codec_rebuild.py").read_text()
    assert "distance_recall(" in src and "MIN_RECALL" in src and "MEAN_RECALL" in src
    assert "0.95" not in src and "0.99" not in src
    assert not hasattr(rebuild, "DISTANCE_TOLERANCE")


# -- on a real coded table -----------------------------------------------------------

DIM = 64


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_two_reads_on_a_coded_table(tmp_path: Path) -> None:
    """26,000 synthetic rows in one namespace, 20 noisy cached queries and one equal to a
    stored row, drawn in any order: the stored one is skipped, every other probe counts,
    and recall is a share."""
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
        "FROM numbers(20)",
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

    a = vcr.parse(["--cache-model", "cache", "--read", "fact_leg"])
    probe = vcr.Probe(Local(), a)
    probe.rows_label, probe.dim = "m", DIM
    read = _entry("fact_leg")
    # the cell-wide statements run on the same table
    (rs,) = probe.read_sets(read, "loom.memory_embeddings")
    assert (rs.org, rs.namespace, rs.rows) == ("o1", "n1", 26_000)
    probe.check_label_mismatch(read, "loom.memory_embeddings")
    probe.read_codecs()
    assert probe.codec_of("loom.memory_embeddings", "embedding")
    assert probe.state(read, "loom.memory_embeddings", probe._bound("o1", "n1")) == (26_000, 0)
    vectors = Local().query("SELECT count() AS n FROM loom.embedding_cache").result_rows
    assert int(vectors[0][0]) == vcr.PROBES + 1
    probe.probe(read, "loom.memory_embeddings", rs, 3.0)
    assert rs.skipped == {"a stored row's own vector": 1}
    assert len(rs.recalls) == vcr.PROBES
    assert all(0.0 <= r <= 1.0 for r in rs.recalls)
    sql = probe.statement(read, "loom.memory_embeddings")
    q = (
        Local()
        .query("SELECT embedding FROM loom.embedding_cache WHERE key = '1'")
        .result_rows[0][0]
    )
    params = {**probe._bound("o1", "n1"), "q": q}
    exact = [float(r[0]) for r in Local().query(sql, params, vcr.EXACT_SETTINGS).result_rows]
    assert len(exact) == read.limit and vcr.distance_recall(exact, exact) == 1.0
