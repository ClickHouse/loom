"""Measure, on a cell's own data, how many of each codes-first read's exact top hits the
quantized codes keep.

Each read in CODED_READS is run twice over the cell's largest namespaces: once exact
(`vector_search_use_quantized_codes = 0`) and once codes-first at its served fetch
multiplier, with the LIMIT the read binds by default. The query vectors are cached
query embeddings of the namespace's own org (`loom.embedding_cache`), never stored rows,
which would find themselves through the codes. A read passes when each of at least
PROBES counting probes keeps MIN_RECALL of the exact top hits and their mean is at least
MEAN_RECALL.

    uv run python -P -m scripts.ops.vector_codes_recall --cache-model <label>
    …  --cache-model <label> --org <org> --namespace <ns>     # one namespace
    …  --cache-model <label> --read fact_leg --read-sets 5

The tool is not in the image: run it from a clone at the deployed version after
`uv sync --locked`, with the deployment's `LOOM_*` environment. It sends SELECTs only,
writes nothing and calls no provider. It reads under the model the cell serves: the
committed dashboard configuration (`provider_runtime.served_settings`) over the
environment, then the stored setting overrides, as every server process does.
Without `--cache-model` it lists the cache's labels: the cache keys a local,
compatible or Bedrock embedder by its own label, not the rows' `embedding_model`.

Every statement goes through a raw client with its codes setting stated: `CHClient`
retries a statement without the codes flag when a replica rejects it, which would
measure an exact read twice. A replica that rejects the flag stops the run.

Exit codes: 0 every read with a read set passed, 1 a read failed, 2 not enough probes,
a refused precondition, or no read with a read set in the run's scope.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if (_ROOT := str(Path(__file__).resolve().parents[2])) not in sys.path:  # run as a file
    sys.path.insert(0, _ROOT)

from server.core.ch_names import database
from server.core.schema.vector_codec_ddl import codec_width
from server.core.vectors import code_tables
from server.core.vectors.codes_state import CODED_COLUMNS_SQL

# not a setting: the gate's bar. A read set at or under a shortlist reads the same rows
# codes-first as exact; 25,000 is 139x the fact leg's 180-row shortlist.
COUNTING_ROWS = 25_000
# not a setting: counting probes a read needs, and a read set needs to pass alone
PROBES = 20
# not a setting: the least share of the exact top hits one probe may keep
MIN_RECALL = 0.95
# not a setting: the least mean share over a read's probes
MEAN_RECALL = 0.99
# not a setting: how far above the exact last distance a coded hit may read and still count
DISTANCE_TOLERANCE = 1e-6
# not a setting: the highest namespace_scan_ceiling_rows the run reports
CEILING_CAP = 1_000_000

EXACT_SETTINGS: dict[str, Any] = {"vector_search_use_quantized_codes": 0}


def coded_settings(multiplier: float) -> dict[str, Any]:
    """The settings of a codes-first read at `multiplier`, as the served reads send them."""
    return {
        "vector_search_use_quantized_codes": 1,
        "vector_search_index_fetch_multiplier": float(multiplier),
    }


def distance_recall(exact: list[float], coded: list[float]) -> float:
    """The share of the exact rows the coded read matched: a coded hit counts when its
    distance is at most the exact last distance plus DISTANCE_TOLERANCE, so ties at the
    boundary are not misses. Both are rounded distances, nearest first; no exact row
    scores 0, so an empty read never passes."""
    if not exact:
        return 0.0
    last = exact[-1] + DISTANCE_TOLERANCE
    return sum(1 for d in coded if d <= last) / len(exact)


@dataclass(frozen=True, kw_only=True)
class Site:
    """A call of `vector_search_settings(` under server/: its file, its enclosing
    function, and the table and column it names. `resolved` says how the table is
    found: `literal`, `module constant`, `code_vector_table` (the rows label's chunk
    table) or `stated` (the call names no table; `table` is the one it reads)."""

    name: str
    file: str
    function: str
    table: str
    column: str = "embedding"
    resolved: str = "literal"


@dataclass(frozen=True, kw_only=True)
class Read(Site):
    """A codes-first read: `read_filter` is the site's live-row predicates with only
    {org}, {ns}, {model} and {dim} bound, so a read set is every row the read could
    reach in a namespace. `filter_files` hold predicates the site takes from a helper."""

    final: bool
    limit: int
    multiplier: str
    read_filter: str
    alias: str = ""
    filter_files: tuple[str, ...] = ()

    def table_for(self, rows_label: str) -> str:
        if self.resolved == "code_vector_table":
            return code_tables.code_vector_table(rows_label)
        return self.table

    def vector(self) -> str:
        return f"{self.alias}.{self.column}" if self.alias else self.column


@dataclass(frozen=True, kw_only=True)
class Unprobed(Site):
    reason: str


_FACT_FILTER = (
    "e.org = {org:String} AND e.namespace = {ns:String}"
    " AND e.embedding_model = {model:String} AND e.embedding_dim > 0"
    " AND e.tombstoned_at IS NULL"
    " AND (e.expires_at IS NULL OR e.expires_at > now())"
    " AND (e.valid_to IS NULL OR e.valid_to > now())"
)
_KNOWLEDGE_FILTER = (
    "org = {org:String} AND namespace = {ns:String}"
    " AND embedding_model = {model:String} AND embedding_dim > 0"
    " AND doc_superseded_at IS NULL"
)
_KNOWLEDGE_FILES = ("server/knowledge/app/search.py", "server/knowledge/domain/live_chunks.py")
_MODEL_ROWS = (
    "org = {org:String} AND namespace = {ns:String}"
    " AND embedding_model = {model:String} AND embedding_dim > 0 AND tombstoned_at IS NULL"
)
_FACT_MULTIPLIER = "memory_search_fact_codes_fetch_multiplier"
_MULTIPLIER = "vector_search_quantized_fetch_multiplier"

CODED_READS: tuple[Read, ...] = (
    Read(
        name="fact_leg",
        file="server/memory/app/retrieval/fact_sql.py",
        function="_fact_leg_sql",
        table="loom.memory_embeddings",
        resolved="stated",
        final=True,
        limit=60,
        multiplier=_FACT_MULTIPLIER,
        alias="e",
        read_filter=_FACT_FILTER,
        filter_files=("server/memory/domain/search_sql.py",),
    ),
    Read(
        name="past_time_vector_leg",
        file="server/memory/store/past_time_search.py",
        function="codes_settings",
        table="loom.memory_embeddings",
        resolved="stated",
        final=True,
        limit=60,
        multiplier=_FACT_MULTIPLIER,
        alias="e",
        read_filter=(
            "e.org = {org:String} AND e.namespace = {ns:String}"
            " AND e.embedding_model = {model:String} AND e.embedding_dim > 0"
        ),
        filter_files=("server/memory/domain/search_sql.py",),
    ),
    Read(
        name="memory_set_peer_scan",
        file="server/memory/store/conflict_candidates.py",
        function="_peer_candidates_sql",
        table="loom.memory_embeddings",
        final=True,
        limit=32,
        multiplier=_MULTIPLIER,
        read_filter=(
            "org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL"
            " AND embedding_dim = {dim:UInt16} AND embedding.size0 = {dim:UInt16}"
        ),
    ),
    Read(
        name="conflict_resolver_nearest",
        file="server/memory/store/conflict_resolver.py",
        function="_nearest_sql",
        table="loom.memory_embeddings",
        final=True,
        limit=32,
        multiplier=_MULTIPLIER,
        read_filter=(
            "org = {org:String} AND namespace = {ns:String}"
            " AND scope = 'private' AND tombstoned_at IS NULL"
            " AND status IN ('active', 'conflicted')"
            " AND (expires_at IS NULL OR expires_at > now())"
            " AND (valid_to IS NULL OR valid_to > now())"
            " AND embedding_model = {model:String}"
            " AND embedding_dim = {dim:UInt16} AND embedding.size0 = {dim:UInt16}"
        ),
    ),
    Read(
        name="derived_date_seed",
        file="server/memory/app/retrieval/derived.py",
        function="_resolve_operand_event_date",
        table="loom.memory_embeddings",
        final=True,
        limit=3,
        multiplier=_MULTIPLIER,
        read_filter=(
            _MODEL_ROWS + " AND status IN ('active', 'superseded', 'conflicted')"
            " AND (expires_at IS NULL OR expires_at > now())"
            " AND (valid_to IS NULL OR valid_to > now())"
            " AND coalesce(temporal_anchor, valid_at) IS NOT NULL"
        ),
    ),
    Read(
        name="memory_chunk_leg",
        file="server/memory/app/retrieval/chunks.py",
        function="_chunk_candidates_sql",
        table="loom.memory_chunks",
        final=False,
        # min(200, 3 x top_k), doubled for the versions stage 2 collapses
        limit=30,
        multiplier=_MULTIPLIER,
        alias="c",
        read_filter=(
            "c.org = {org:String} AND c.namespace = {ns:String}"
            " AND c.embedding_model = {model:String} AND c.embedding_dim > 0"
            " AND c.tombstoned_at IS NULL"
        ),
    ),
    Read(
        name="session_summary_leg",
        file="server/memory/app/retrieval/summaries.py",
        function="fetch_session_summaries",
        table="loom.session_summaries",
        column="summary_embedding",
        final=True,
        limit=20,
        multiplier=_MULTIPLIER,
        read_filter=_MODEL_ROWS,
    ),
    Read(
        name="entity_boost_edges",
        file="server/memory/app/search/ann_entity_boosts.py",
        function="_one_entity",
        table="loom.entity_vectors",
        column="entity_embedding",
        final=True,
        limit=400,
        multiplier=_MULTIPLIER,
        read_filter=(
            "org = {org:String} AND namespace = {ns:String}"
            " AND embedding_dim > 0 AND tombstoned_at IS NULL"
        ),
    ),
    Read(
        name="knowledge_scan",
        file="server/knowledge/app/search.py",
        function="_scan",
        table="loom.chunks",
        final=False,
        limit=20,
        multiplier=_MULTIPLIER,
        read_filter=_KNOWLEDGE_FILTER,
        filter_files=_KNOWLEDGE_FILES,
    ),
    Read(
        name="knowledge_tie_group",
        file="server/knowledge/store/lexical.py",
        function="tie_group",
        table="loom.chunks",
        final=False,
        limit=5,
        multiplier=_MULTIPLIER,
        read_filter=_KNOWLEDGE_FILTER,
        filter_files=_KNOWLEDGE_FILES,
    ),
    Read(
        name="conversation_search",
        file="server/knowledge/app/conversation_search.py",
        function="vector_search",
        table="loom.conversation_embeddings",
        final=True,
        limit=22,
        multiplier=_MULTIPLIER,
        read_filter=_MODEL_ROWS,
    ),
    Read(
        name="code_cards",
        file="server/code/store/index/search.py",
        function="vector_search_cards",
        table="loom.code_summaries",
        final=True,
        limit=15,
        multiplier="code_search_cards_fetch_multiplier",
        read_filter=_MODEL_ROWS + " AND scope_type = 'file' AND summary != ''",
    ),
    Read(
        name="code_chunks",
        file="server/code/store/index/search.py",
        function="vector_search_chunks",
        table="",
        resolved="code_vector_table",
        final=True,
        limit=200,
        multiplier=_MULTIPLIER,
        read_filter=_MODEL_ROWS,
    ),
    Read(
        name="code_answer_cache",
        file="server/code/store/index/answers.py",
        function="_candidate_sql",
        table="loom.code_answers",
        column="question_embedding",
        final=True,
        limit=5,
        multiplier=_MULTIPLIER,
        read_filter=(
            "org = {org:String} AND namespace = {ns:String}"
            " AND embedding_model = {model:String} AND tombstoned_at IS NULL"
            " AND answer != '' AND entry_kind = 'answer'"
        ),
    ),
    Read(
        name="tracker_embed",
        file="server/tracker/store/embed.py",
        function="nearest",
        table="loom.qa_item_embeddings",
        resolved="module constant",
        final=True,
        limit=50,
        multiplier="tracker_embed_fetch_multiplier",
        read_filter=(
            "org = {org:String} AND namespace = {ns:String}"
            " AND tombstoned_at IS NULL AND embedding_dim = {dim:UInt16}"
        ),
    ),
)

SECOND_LABEL_READS: tuple[Unprobed, ...] = (
    Unprobed(
        name="code_shortlist",
        file="server/code/store/index/search.py",
        function="vector_shortlist_ids",
        table="",
        resolved="code_vector_table",
        reason=(
            "runs only under a second code model's label, with that model's query vector "
            "(code_search_vector_shortlist > 0), which the cache does not hold under a label "
            "this tool can name; the line below says where each served second label reads"
        ),
    ),
)

SKIPPED_SHAPES: tuple[Unprobed, ...] = (
    Unprobed(
        name="derived_current_state",
        file="server/memory/app/retrieval/derived.py",
        function="fetch_current_state_observation",
        table="loom.memory_embeddings",
        reason="ranks over a window function under a subquery (`OVER (`): always exact",
    ),
    Unprobed(
        name="entity_summaries",
        file="server/memory/app/retrieval/summaries.py",
        function="fetch_entity_summaries",
        table="loom.entity_summaries",
        column="summary_embedding",
        reason="a second sort key and `LIMIT 1 BY` entity: always exact",
    ),
)

# coded columns no CODED_READS entry ranks, with why
UNRANKED: dict[str, str] = {
    "memory_embeddings.memory_key_embedding": (
        "the fact leg ranks the key axis only inside least(...), which the codes cannot shortlist"
    ),
    "entity_summaries.summary_embedding": "ranked only by a statement shape that is always exact",
    "categories.embedding": "no read ranks it",
}


class Refused(Exception):
    """A precondition the run cannot measure past; exit 2."""


@dataclass
class ReadSet:
    org: str
    namespace: str
    rows: int
    recalls: list[float] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)

    def passed(self) -> bool:
        return len(self.recalls) >= PROBES and meets_bar(self.recalls)

    def report(self) -> dict[str, Any]:
        return {
            "org": self.org,
            "namespace": self.namespace,
            "rows": self.rows,
            **summary(self.recalls),
            "not_counted": dict(self.skipped),
        }


def meets_bar(recalls: list[float]) -> bool:
    return min(recalls) >= MIN_RECALL and statistics.mean(recalls) >= MEAN_RECALL


def summary(recalls: list[float]) -> dict[str, Any]:
    return {
        "probes": len(recalls),
        "min": round(min(recalls), 4) if recalls else None,
        "mean": round(statistics.mean(recalls), 4) if recalls else None,
    }


def verdict(read_sets: list[ReadSet]) -> str:
    """FAIL, PASS, NOT ENOUGH or NO READ SET over the counting probes of every read set."""
    if not read_sets:
        return "NO READ SET"
    recalls = [r for rs in read_sets for r in rs.recalls]
    if recalls and min(recalls) < MIN_RECALL:
        return "FAIL"
    if len(recalls) >= PROBES:
        return "PASS" if statistics.mean(recalls) >= MEAN_RECALL else "FAIL"
    return "NOT ENOUGH"


def ceiling(results: dict[Read, list[ReadSet]]) -> int:
    """The smallest, over the reads of memory_embeddings.embedding (the rows
    namespace_scan_ceiling_rows counts), of each one's largest passed read set."""
    largest = [
        max(rs.rows for rs in sets if rs.passed())
        for read, sets in results.items()
        if read.table == "loom.memory_embeddings"
        and read.column == "embedding"
        and any(rs.passed() for rs in sets)
    ]
    return min(min(largest), CEILING_CAP) if largest else COUNTING_ROWS


def conjuncts(read_filter: str) -> list[str]:
    """`read_filter` split on its top-level ANDs."""
    out, depth, start, i = [], 0, 0, 0
    while i < len(read_filter):
        ch = read_filter[i]
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0 and read_filter.startswith(" AND ", i):
            out.append(read_filter[start:i].strip())
            i += 5
            start = i
            continue
        i += 1
    out.append(read_filter[start:].strip())
    return out


def _without(read_filter: str, *dropped: str) -> str:
    return " AND ".join(c for c in conjuncts(read_filter) if not c.endswith(dropped))


def _model_filtered(read: Read) -> bool:
    return any(c.endswith("embedding_model = {model:String}") for c in conjuncts(read.read_filter))


class _Reader:
    """The async `query_all` the server's own readers take, over the raw client, so
    the settings reads go through the same connection as the probes."""

    def __init__(self, ch: Any) -> None:
        self.ch = ch

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        result = self.ch.query(sql, parameters=params or {})
        return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]


def parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="vector_codes_recall", description="Measure codes-first recall on a cell's own data."
    )
    p.add_argument("--cache-model", default="", help="the loom.embedding_cache label to probe with")
    p.add_argument("--org", default="", help="probe this org only")
    p.add_argument("--namespace", default="", help="with --org: probe this namespace only")
    p.add_argument("--read", default="", help="probe this CODED_READS entry only")
    # not a setting: bounds the run's time only
    p.add_argument("--read-sets", type=int, default=3, help="namespaces probed per read")
    a = p.parse_args(argv)
    if a.namespace and not a.org:
        p.error("--namespace needs --org")
    if a.read and a.read not in {r.name for r in CODED_READS}:
        p.error(f"no read is named {a.read!r}")
    return a


class Probe:
    def __init__(self, ch: Any, args: argparse.Namespace) -> None:
        self.ch, self.a = ch, args
        self.rows_label = ""
        self.dim = 0
        self.coded: dict[tuple[str, str], str] = {}  # (table, column) -> codec

    def out(self, line: str) -> None:
        print(line, flush=True)

    def q(
        self, sql: str, params: dict[str, Any] | None = None, settings: dict[str, Any] | None = None
    ) -> list[Any]:
        return list(self.ch.query(sql, parameters=params or {}, settings=settings).result_rows)

    # -- the settings in force -------------------------------------------------------
    def adopt_served_settings(self) -> bool:
        """Take the served model configuration and the stored overrides; whether every
        replica knows the codes setting."""
        from server.core import settings_overrides
        from server.core.vectors import quantized_setting
        from server.insights.app import provider_runtime
        from server.insights.store.provider_configuration import configurations
        from server.settings import settings

        reader = _Reader(self.ch)

        async def load() -> tuple[dict[str, Any], bool]:
            rows = await configurations(ch=reader)  # type: ignore[arg-type]
            # before any field is set: the environment's values are captured here
            try:
                served = provider_runtime.served_settings(rows)
            # each is why the server holds model work or refuses to start
            except (provider_runtime.ServedSettingsRefused, RuntimeError, ValueError) as e:
                raise Refused(f"served model configuration: {e}") from None
            for name, value in served.items():
                setattr(settings, name, value)
            code_tables.reset()
            await settings_overrides.refresh(ch=reader)  # type: ignore[arg-type]
            return served, await quantized_setting.probe_vector_search_settings(reader)

        served, every_replica = asyncio.run(load())
        for name in served:
            self.out(f"served {name} = {getattr(settings, name)!r} ({_source(name)})")
        return every_replica

    # -- preconditions ---------------------------------------------------------------
    def check_labels(self) -> None:
        from server.embedding.embedder import served_model_label
        from server.settings import settings

        self.rows_label = served_model_label(settings.embedding_model)
        self.dim = int(settings.embedding_dim)
        self.out(f"rows label {self.rows_label!r}, width {self.dim}")
        org = "WHERE org = {org:String}" if self.a.org else ""
        labels = self.q(
            f"SELECT model, dim, count() AS n FROM loom.embedding_cache {org} "
            "GROUP BY model, dim ORDER BY n DESC",
            {"org": self.a.org},
        )
        if not self.a.cache_model:
            for model, dim, n in labels:
                self.out(f"cache label {model!r} dim {dim} rows {n}")
            raise Refused("name the cache label of the served embedder with --cache-model")
        widths = {int(dim) for model, dim, _ in labels if model == self.a.cache_model}
        if self.dim not in widths:
            raise Refused(
                f"cache label {self.a.cache_model!r} holds no vectors at the served width "
                f"{self.dim} (widths {sorted(widths)})"
            )

    def read_codecs(self) -> None:
        for table, column, codec, _ in self.q(CODED_COLUMNS_SQL, {"db": database()}):
            self.coded[(f"loom.{table}", str(column))] = str(codec)

    def codec_of(self, table: str, column: str) -> str:
        return self.coded.get((table, column), "")

    def check_second_labels(self) -> None:
        from server.settings import settings

        labels = [m.strip() for m in settings.code_search_vector_models.split(",") if m.strip()]
        for label in labels:
            if label == self.rows_label:
                continue
            table = code_tables.code_vector_table(label)
            coded = bool(self.codec_of(table, "embedding"))
            largest = self.q(
                f"SELECT count() AS n FROM {table} FINAL WHERE embedding_model = {{model:String}} "
                "AND embedding_dim > 0 AND tombstoned_at IS NULL "
                "GROUP BY org, namespace ORDER BY n DESC LIMIT 1",
                {"model": label},
            )
            n = int(largest[0][0]) if largest else 0
            state = "coded" if coded else "plain, read exact"
            self.out(f"second label {label!r}: {table} {state}, largest namespace {n} rows")
            if coded and n >= COUNTING_ROWS:
                raise Refused(
                    f"second label {label!r} reads codes-first on {table}, unmeasured: "
                    "its chunk scan and the code shortlist cannot be probed"
                )

    def check_label_mismatch(self, read: Read, table: str) -> None:
        """A counting namespace whose rows are all under other labels: no read under the
        rows label reaches it, so its NO READ SET would be a false pass."""
        rest = _without(self.scope_filter(read), "{model:String}")
        model = f"{read.alias}.embedding_model" if read.alias else "embedding_model"
        rows = self.q(
            f"SELECT org, namespace, countIf({model} = {{model:String}}) AS served, count() AS n, "
            f"groupUniqArray(5)({model}) AS labels FROM {self._from(read, table)} WHERE {rest} "
            "GROUP BY org, namespace HAVING n >= {counting:UInt64} AND served = 0 "
            "ORDER BY n DESC LIMIT 5",
            {**self._bound(self.a.org, self.a.namespace), "counting": COUNTING_ROWS},
        )
        if rows:
            org, ns, _, n, labels = rows[0]
            raise Refused(
                f"LABEL MISMATCH on {read.name}: {org}/{ns} holds {n} rows under "
                f"{sorted(labels)} and none under {self.rows_label!r}"
            )

    # -- probes ----------------------------------------------------------------------
    def _from(self, read: Read, table: str) -> str:
        alias = f" AS {read.alias}" if read.alias else ""
        return f"{table}{alias}{' FINAL' if read.final else ''}"

    def _bound(self, org: str, ns: str) -> dict[str, Any]:
        return {"org": org, "ns": ns, "model": self.rows_label, "dim": self.dim}

    def scope_filter(self, read: Read) -> str:
        """The read filter over the run's scope: the cell, an org or one namespace."""
        if self.a.namespace:
            return read.read_filter
        if self.a.org:
            return _without(read.read_filter, "{ns:String}")
        return _without(read.read_filter, "{org:String}", "{ns:String}")

    def read_sets(self, read: Read, table: str) -> list[ReadSet]:
        where = self.scope_filter(read)
        rows = self.q(
            f"SELECT {self._col(read, 'org')} AS o, {self._col(read, 'namespace')} AS ns, "
            f"count() AS n FROM {self._from(read, table)} WHERE {where} "
            "GROUP BY o, ns HAVING n >= {counting:UInt64} ORDER BY n DESC LIMIT {sets:UInt32}",
            {
                **self._bound(self.a.org, self.a.namespace),
                "counting": COUNTING_ROWS,
                "sets": self.a.read_sets,
            },
        )
        return [ReadSet(str(o), str(ns), int(n)) for o, ns, n in rows]

    def _col(self, read: Read, name: str) -> str:
        return f"{read.alias}.{name}" if read.alias else name

    def state(self, read: Read, table: str, params: dict[str, Any]) -> tuple[int, int]:
        """The read set's row count and its table's active patch parts."""
        n = self.q(
            f"SELECT count() FROM {self._from(read, table)} WHERE {read.read_filter}", params
        )
        patches = sum(
            int(p or 0)
            for t, _, _, p in self.q(CODED_COLUMNS_SQL, {"db": database()})
            if f"loom.{t}" == table
        )
        return int(n[0][0]), patches

    def statement(self, read: Read, table: str) -> str:
        dist = f"cosineDistance({read.vector()}, {{q:Array(Float32)}})"
        return (
            f"SELECT round({dist}, 6) AS d FROM {self._from(read, table)} "
            f"WHERE {read.read_filter} ORDER BY {dist} ASC LIMIT {read.limit}"
        )

    def probe(self, read: Read, table: str, rs: ReadSet, multiplier: float) -> None:
        vectors = self.q(
            "SELECT embedding FROM loom.embedding_cache WHERE org = {org:String} "
            "AND model = {cm:String} AND dim = {dim:UInt16} ORDER BY rand() LIMIT {n:UInt32}",
            {"org": rs.org, "cm": self.a.cache_model, "dim": self.dim, "n": PROBES * 2},
        )
        sql = self.statement(read, table)
        for (vector,) in vectors:
            if len(rs.recalls) >= PROBES:
                return
            params = {**self._bound(rs.org, rs.namespace), "q": [float(x) for x in vector]}
            before = self.state(read, table, params)
            exact = [float(r[0]) for r in self.q(sql, params, EXACT_SETTINGS)]
            if exact and exact[0] <= DISTANCE_TOLERANCE:
                rs.skipped["a stored row's own vector"] += 1
                continue
            try:
                coded = [float(r[0]) for r in self.q(sql, params, coded_settings(multiplier))]
            except Exception as e:  # noqa: BLE001 — a rejected codes flag stops the run, no exact retry
                raise Refused(f"the codes-first read of {read.name} failed: {e}") from None
            after = self.state(read, table, params)
            if before[0] != after[0]:
                rs.skipped["rows changed during the probe"] += 1
            elif before[1] or after[1]:
                rs.skipped["patch parts, where the served reads are exact"] += 1
            else:
                rs.recalls.append(distance_recall(exact, coded))

    def measure(self, read: Read) -> tuple[dict[str, Any], list[ReadSet] | None]:
        from server.settings import settings

        table = read.table_for(self.rows_label)
        multiplier = float(getattr(settings, read.multiplier))
        line: dict[str, Any] = {
            "read": read.name,
            "table": table,
            "column": read.column,
            "limit": read.limit,
            "multiplier": multiplier,
            "multiplier_name": read.multiplier,
            "multiplier_source": _source(read.multiplier),
        }
        codec = self.codec_of(table, read.column)
        if not codec:
            return {**line, "verdict": "PLAIN"}, None
        if codec_width(codec) != self.dim:
            raise Refused(
                f"{table}.{read.column} is coded at width {codec_width(codec)}, "
                f"not the served {self.dim}"
            )
        if _model_filtered(read):
            self.check_label_mismatch(read, table)
        sets = self.read_sets(read, table)
        for rs in sets:
            self.probe(read, table, rs, multiplier)
        recalls = [r for rs in sets for r in rs.recalls]
        return {
            **line,
            "read_sets": [rs.report() for rs in sets],
            **summary(recalls),
            "verdict": verdict(sets),
        }, sets

    def run(self) -> int:
        if not self.adopt_served_settings():
            raise Refused("a replica does not know vector_search_use_quantized_codes")
        self.check_labels()
        self.read_codecs()
        self.check_second_labels()
        reads = [r for r in CODED_READS if not self.a.read or r.name == self.a.read]
        results: dict[Read, list[ReadSet]] = {}
        verdicts = []
        for read in reads:
            line, sets = self.measure(read)
            self.out(json.dumps(line, sort_keys=True))
            if sets is not None:
                results[read] = sets
                verdicts.append(line["verdict"])
        for site in (*SECOND_LABEL_READS, *SKIPPED_SHAPES):
            self.out(f"not probed {site.name}: {site.reason}")
        for column, reason in UNRANKED.items():
            self.out(f"not ranked {column}: {reason}")
        if "FAIL" in verdicts:
            overall, rc = "FAIL", 1
        elif "NOT ENOUGH" in verdicts:
            overall, rc = "NOT ENOUGH", 2
        elif "PASS" not in verdicts:
            overall, rc = "NO READ SET", 2
        else:
            overall, rc = "PASS", 0
        self.out(f"verdict {overall}; ceiling {ceiling(results)} rows")
        return rc


def _source(name: str) -> str:
    from server.core import settings_overrides

    return str(settings_overrides.row(name)["source"])


def main(argv: list[str] | None = None, ch: Any = None) -> int:
    a = parse(argv)
    if ch is None:
        from server.core.schema import migrate

        ch = migrate.client()
    try:
        return Probe(ch, a).run()
    except Refused as e:
        print(f"REFUSED: {e}", flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())
