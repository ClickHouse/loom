"""A read of co-occurrence pairs at a past time on clickhouse-local against the production
tables. Its support test counts no link of two kinds of version, as a read of relations
does (`tests/unit/test_graph_support_past_local_ch.py`): a redacted version, and every
version of a key at or below the key's newest version an `anonymize` expiry wrote. A
version written above that one keeps its links, as does every version of a key no expiry
anonymized. A hop of a walk over pairs, ranked by the pair's weight or with the
neighbour's degree, a frontier of a path over pairs, each whole and windowed, and the
expansion hop of a search at the query's date answer alike. The expansion reads several
namespaces and takes that version per namespace, so an expiry in one withholds nothing of
a key of the same name in another."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.memory.app.retrieval.graph import _edge_validity
from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
    ANONYMIZED_VALUE,
)
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store.fact_graph import _edge_set_sql, _path_frontier_sql, _traverse_hop_sql
from server.memory.store.fact_relations import interval_sql
from server.memory.store.graph_reads import expansion_hop_sql
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run, view
from tests.unit.test_graph_support_past_local_ch import (
    ENDED,
    EXPIRED,
    LONG,
    REDACTED_ONLY,
    STAMPED,
    _sha,
)

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

# `operator_edges` holds the asserted links an expansion hop reads beside the pairs, and
# `entity_degree` the degrees a hop ranked by `specificity` or `cosine` joins: it is
# empty here, so every neighbour ranks by its pair alone.
PAIR_TABLES = (
    "memory",
    "memory_versions",
    "entity_edges",
    "entity_edge_rows",
    "operator_edges",
    "entity_degree",
)
TABLES = [*(ddl(t) for t in PAIR_TABLES), view("memory_versions_mv")]
PARAMS: dict[str, Any] = {
    "org": "o",
    "ns": "eng",
    "as_of": datetime(2024, 5, 1),
    "qd": "2024-05-01",
    "anonymized": ANONYMIZED_REASON,
    "frontier": ["alice"],
    "visited": ["alice"],
    "seeds": ["alice"],
    "exclude": ["alice"],
    "top_k_per_hop": 50,
    "min_co": 1,
    "lim": 50,
}
# The memory id of each key the fixture writes, by its namespace and key.
IDS = {
    ("eng", "team"): "00000000-0000-0000-0000-000000000011",
    ("eng", "plain"): "00000000-0000-0000-0000-000000000012",
    ("eng", "scrubbed"): "00000000-0000-0000-0000-000000000013",
    ("ops", "team"): "00000000-0000-0000-0000-000000000014",
    ("ops", "plain"): "00000000-0000-0000-0000-000000000015",
    ("ops", "long"): "00000000-0000-0000-0000-000000000016",
}


def _version(at: tuple[str, str], version: int, value: str, **columns: str) -> str:
    """A version of the key `at`, a namespace and a key name, that holds `value` at its
    hash, unless `columns` name another."""
    row = {
        "org": "o",
        "namespace": at[0],
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "memory_key": at[1],
        "memory_id": IDS[at],
        "memory_type": "fact",
        "value": value,
        "content_sha256": _sha(value),
        "status": "active",
        **columns,
    }
    values = ", ".join(f"'{v}'" for v in row.values())
    return f"INSERT INTO loom.memory ({', '.join(row)}, version) VALUES ({values}, {version})"


def _stamped(at: tuple[str, str], version: int, reason: str) -> str:
    """The version an expiry writes over the key `at` when `reason` starts with its
    marker: the marker value and its hash under `reason`, with its redaction time."""
    stamp = {"content_sha256": ANONYMIZED_SHA, "redaction_reason": reason, "redacted_at": STAMPED}
    return _version(at, version, ANONYMIZED_VALUE, **stamp)


def _named(at: tuple[str, str], value: str, other: str, *, ended: bool = True) -> list[str]:
    """The pair of alice and `other` as the version of the key `at` that held `value`
    named it: one observation, with a recorded end unless `ended` is false, and its link
    at that value."""
    namespace, key = at
    end = f"'{ENDED}'" if ended else "NULL"
    return [
        "INSERT INTO loom.entity_edges (org, namespace, entity_a, entity_b, last_seen, valid_to)"
        f" VALUES ('o', '{namespace}', 'alice', '{other}', '2024-04-01 00:00:00', {end})",
        "INSERT INTO loom.entity_edge_rows (org, namespace, memory_id, user_id, content_sha256,"
        " entity_a, entity_b, agent, session_id, memory_key)"
        f" VALUES ('o', '{namespace}', '{IDS[at]}', '-', '{_sha(value)}', 'alice', '{other}',"
        f" 'bot', '-', '{key}')",
    ]


def _rows(reason: str) -> list[str]:
    """Five keys of two namespaces, each version that held text naming alice with one
    other entity. In `eng`, `team` names `cara` below a version stamped with `reason`,
    `bob` above it and `dana` in its head, whose observation has no recorded end; `plain`
    names `erin` in a version no stamp covers; `scrubbed` names `frank` in a redacted
    version. In `ops`, `team` names `gina` in a version older than the stamp on the
    `team` of `eng`, and `plain` names `hana` below a version stamped with `reason` that
    is newer than every version of the `plain` of `eng`."""
    team, plain, scrubbed = ("eng", "team"), ("eng", "plain"), ("eng", "scrubbed")
    return [
        _version(team, 1, "Alice manages Cara"),
        *_named(team, "Alice manages Cara", "cara"),
        _stamped(team, 2, reason),
        _version(team, 3, "Alice pairs with Bob"),
        *_named(team, "Alice pairs with Bob", "bob"),
        _version(team, 4, "Alice mentors Dana"),
        *_named(team, "Alice mentors Dana", "dana", ended=False),
        _version(plain, 1, "Alice coaches Erin"),
        *_named(plain, "Alice coaches Erin", "erin"),
        _version(plain, 2, "Mondays are for planning"),
        _version(
            scrubbed,
            1,
            REDACTED_VALUE,
            content_sha256=_sha("Alice lunches with Frank"),
            redacted_at=STAMPED,
            redaction_reason="a request|admin",
        ),
        *_named(scrubbed, "Alice lunches with Frank", "frank"),
        _version(scrubbed, 2, "Nothing to add"),
        _version(("ops", "team"), 1, "Alice reviews Gina"),
        *_named(("ops", "team"), "Alice reviews Gina", "gina"),
        _version(("ops", "team"), 2, "Fridays are for reviews"),
        _version(("ops", "plain"), 1, "Alice hosts Hana"),
        *_named(("ops", "plain"), "Alice hosts Hana", "hana"),
        _stamped(("ops", "plain"), 9, reason),
    ]


VALID = f"AND {interval_sql(past=True)}"


def _hop(*, windowed: bool = False, rank_by: str = "co_occur") -> str:
    return _traverse_hop_sql(
        typed=False,
        relation_predicate="",
        validity_predicate=VALID,
        rank_by=rank_by,
        supported=True,
        past=True,
        windowed=windowed,
    )


def _frontier(*, windowed: bool = False) -> str:
    edges = _edge_set_sql(
        typed=False, relation_predicate="", validity_predicate=VALID, open_ended=True
    )
    return _path_frontier_sql(edges, supported=True, past=True, windowed=windowed)


EXPANSION = expansion_hop_sql(_edge_validity(True, PARAMS["qd"]), supported=True, past=True)
BOTH = ["eng", "ops"]
# Each statement that serves pairs at a past time, with the column that names the entity
# a pair of alice reaches and the namespaces it reads.
READS: dict[str, tuple[str, str, list[str]]] = {
    "hop": (_hop(), "dst", ["eng"]),
    "hop windowed": (_hop(windowed=True), "dst", ["eng"]),
    "hop by specificity": (_hop(rank_by="specificity"), "dst", ["eng"]),
    "hop windowed by cosine": (_hop(windowed=True, rank_by="cosine"), "dst", ["eng"]),
    "path frontier": (_frontier(), "dst", ["eng"]),
    "path frontier windowed": (_frontier(windowed=True), "dst", ["eng"]),
    "expansion": (EXPANSION, "neighbor", ["eng"]),
    "expansion of two namespaces": (EXPANSION, "neighbor", BOTH),
}


@pytest.fixture(scope="module", params=[*EXPIRED, REDACTED_ONLY])
def kept(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, str]:
    """Where the fixture's rows are kept, and the reason its stamped versions carry."""
    path = tmp_path_factory.mktemp("pairs-past")
    run([*TABLES, *_rows(request.param)], "SELECT 1", path=path)
    return path, request.param


@pytest.mark.parametrize("read", sorted(READS))
def test_a_past_time_read_of_pairs_counts_no_link_of_a_redacted_version_or_up_to_an_anonymized_one(
    kept: tuple[Path, str], read: str
) -> None:
    # Fails when a read of pairs at a past time counts the link of a version at or below
    # its key's newest version an expiry anonymized, under either form of the marker,
    # counts none of a later version or of another key, takes a redaction whose reason
    # does not start with the marker for an expiry, counts the link of a redacted version,
    # or reads a key's newest anonymized version across two namespaces' keys of one name.
    sql, column, scope = READS[read]
    path, reason = kept
    rows = run([], sql, {**PARAMS, "ns_scope": scope, "tested": scope}, path=path)
    reached = {str(r[column]) for r in rows if not r.get("short")}
    # `frank` is never served: its version is redacted. `cara` and `hana` are served only
    # where the stamp above them is no expiry's: it then withholds its own text alone.
    # `gina` and `erin` are served though the other namespace's key of their name holds a
    # newer stamp.
    two = "ops" in scope
    served = {"bob", "dana", "erin"} | ({"gina"} if two else set())
    below_a_stamp = {"cara"} | ({"hana"} if two else set())
    assert reached == served | (set() if reason in EXPIRED else below_a_stamp)


def _long_rows() -> list[str]:
    """The key `long` of `ops`: `LONG` versions, the first of which names alice with
    `olga`."""
    columns = "org, namespace, agent, user_id, session_id, memory_key, memory_id"
    columns += ", memory_type, value, content_sha256, status, version"
    text = "concat('Alice met Olga ', toString(number))"
    return [
        f"INSERT INTO loom.memory ({columns}) SELECT 'o', 'ops', 'bot', '-', '-', 'long',"
        f" '{IDS['ops', 'long']}', 'fact', {text}, lower(hex(SHA256({text}))), 'active',"
        f" number + 1 FROM numbers({LONG})",
        *_named(("ops", "long"), "Alice met Olga 0", "olga"),
    ]


def test_the_links_read_of_a_scope_s_versions_reaches_the_marked_keys_alone(
    tmp_path: Path,
) -> None:
    # Fails when the read of the versions a link names, over the namespaces of a scope,
    # reaches a linked key that holds no mark: the `IN` over `marked` cuts it to the marked
    # keys' granules without ClickHouse's join runtime filters, so it reads the long key's
    # versions only once an expiry's stamp marks the key.
    run([*TABLES, *_rows(ANONYMIZED_REASON), *_long_rows()], "SELECT 1", path=tmp_path)
    at = {**PARAMS, "ns_scope": BOTH, "tested": BOTH}
    plain_join = {"enable_join_runtime_filters": 0}
    before, unmarked = rows_read(EXPANSION, at, path=tmp_path, settings=plain_join)
    assert "olga" in {r["neighbor"] for r in before}
    stamp = _stamped(("ops", "long"), LONG + 1, ANONYMIZED_REASON)
    after, marked = rows_read(EXPANSION, at, path=tmp_path, settings=plain_join, setup=[stamp])
    assert "olga" not in {r["neighbor"] for r in after}
    assert marked - unmarked > LONG // 2
