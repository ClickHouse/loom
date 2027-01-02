"""A relation read at a past time on clickhouse-local against the production tables. Its
support test counts no link of two kinds of version: a redacted version, and every
version of a key at or below the key's newest version an `anonymize` expiry wrote, whose
`redaction_reason` starts with `expire_reasons.ANONYMIZED_REASON`. A version written
above that one keeps its links, as does every version of a key no expiry anonymized, and
the newest such version is read per key under its whole identity, so one user's expiry
withholds nothing of another's key. A link names a value by its hash, so a version above
that one that holds the text of one below it shares that version's link, which counts
for neither. `facts.list`, whole and over a registered relation's forms, `facts.related`,
a labeled hop and a closure's hop answer alike, windowed and whole."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
    ANONYMIZED_VALUE,
)
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store.fact_graph import _traverse_hop_sql
from server.memory.store.fact_relations import (
    interval_sql,
    list_sql,
    oriented_list_sql,
    related_sql,
    related_window_sql,
)
from server.memory.store.graph_support import WINDOW
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

TABLES = [
    *(ddl(t) for t in ("memory", "memory_versions", "entity_triples", "entity_triple_rows")),
    view("memory_versions_mv"),
]
ENDED = "2024-06-01 00:00:00"
STAMPED = "2024-05-20 00:00:00"
# The entities the fixture's relations from alice reach, each under a relation of its own.
OBJECTS = ("bob", "cara", "dana", "erin", "frank", "gina", "hana", "ivan", "judy", "lena", "mona")
PARAMS: dict[str, Any] = {
    "org": "o",
    "ns": "eng",
    "as_of": datetime(2024, 5, 1),
    "anonymized": ANONYMIZED_REASON,
    "lim": 50,
    "ent": ["alice"],
    "frontier": ["alice"],
    "visited": ["alice"],
    "top_k_per_hop": 50,
    "min_co": 1,
    "cap": 50,
    "fwd": [f"{obj}s" for obj in OBJECTS],
    "shown": "knows",
}
# The memory id of each key the fixture writes, by its user and key.
IDS = {
    ("-", "team"): "00000000-0000-0000-0000-000000000001",
    ("-", "plain"): "00000000-0000-0000-0000-000000000002",
    ("-", "scrubbed"): "00000000-0000-0000-0000-000000000003",
    ("u2", "team"): "00000000-0000-0000-0000-000000000004",
    ("-", "untimed"): "00000000-0000-0000-0000-000000000005",
    ("-", "again"): "00000000-0000-0000-0000-000000000006",
    ("-", "unsaid"): "00000000-0000-0000-0000-000000000007",
    ("-", "twice"): "00000000-0000-0000-0000-000000000008",
    ("-", "long"): "00000000-0000-0000-0000-000000000009",
}


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _version(key: str, version: int, value: str, *, user: str = "-", **columns: str) -> str:
    """A version of `key` under `user` that holds `value` at its hash, unless `columns`
    name another."""
    row = {
        "org": "o",
        "namespace": "eng",
        "agent": "bot",
        "user_id": user,
        "session_id": "-",
        "memory_key": key,
        "memory_id": IDS[user, key],
        "memory_type": "fact",
        "value": value,
        "content_sha256": _sha(value),
        "status": "active",
        **columns,
    }
    values = ", ".join(f"'{v}'" for v in row.values())
    return f"INSERT INTO loom.memory ({', '.join(row)}, version) VALUES ({values}, {version})"


def _stamped(key: str, version: int, reason: str, *, user: str = "-", timed: bool = True) -> str:
    """The version an expiry writes over `key` when `reason` starts with its marker: the
    marker value and its hash under `reason`, with its redaction time unless `timed` is
    false."""
    columns = {"content_sha256": ANONYMIZED_SHA, "redaction_reason": reason}
    if timed:
        columns["redacted_at"] = STAMPED
    return _version(key, version, ANONYMIZED_VALUE, user=user, **columns)


def _stated(key: str, value: str, obj: str, *, user: str = "-", ended: bool = True) -> list[str]:
    """`alice <obj>s <obj>` as the version of `key` that held `value` stated it: one
    observation, with a recorded end unless `ended` is false, and its link at that value."""
    triple = f"'alice', '{obj}s', '{obj}'"
    end = f"'{ENDED}'" if ended else "NULL"
    return [
        "INSERT INTO loom.entity_triples (org, namespace, subject, relation, object,"
        f" last_seen, valid_to) VALUES ('o', 'eng', {triple}, '2024-04-01 00:00:00', {end})",
        "INSERT INTO loom.entity_triple_rows (org, namespace, memory_id, user_id,"
        " content_sha256, subject, relation, object, inferred, agent, session_id, memory_key)"
        f" VALUES ('o', 'eng', '{IDS[user, key]}', '{user}', '{_sha(value)}', {triple}, false,"
        f" 'bot', '-', '{key}')",
    ]


def _rows(reason: str) -> list[str]:
    """Eight keys, each version that held text stating one relation from alice, named by
    its object. `team` holds `cara` below a version stamped with `reason`, `bob` above it
    and `dana` in its head, whose observation has no recorded end. `plain` holds `erin` in
    a version no stamp covers. `scrubbed` holds `frank` in a redacted version, and
    `unsaid` holds `judy` in one redacted with no reason. Another user's `team` holds
    `gina` below a version stamped with `reason` that is newer than every version of the
    first `team`. `untimed` holds `hana` below a version that carries `reason` and no
    redaction time. `again` holds `ivan` below a version stamped with `reason` and in its
    head, which holds the same text: one link, one observation with no recorded end.
    `twice` holds `lena` between two versions stamped with `reason` and `mona` above
    both."""
    return [
        _version("team", 1, "Alice manages Cara"),
        *_stated("team", "Alice manages Cara", "cara"),
        _stamped("team", 2, reason),
        _version("team", 3, "Alice pairs with Bob"),
        *_stated("team", "Alice pairs with Bob", "bob"),
        _version("team", 4, "Alice mentors Dana"),
        *_stated("team", "Alice mentors Dana", "dana", ended=False),
        _version("plain", 1, "Alice coaches Erin"),
        *_stated("plain", "Alice coaches Erin", "erin"),
        _version("plain", 2, "Mondays are for planning"),
        _version(
            "scrubbed",
            1,
            REDACTED_VALUE,
            content_sha256=_sha("Alice lunches with Frank"),
            redacted_at=STAMPED,
            redaction_reason="a request|admin",
        ),
        *_stated("scrubbed", "Alice lunches with Frank", "frank"),
        _version("scrubbed", 2, "Nothing to add"),
        _version(
            "unsaid",
            1,
            REDACTED_VALUE,
            content_sha256=_sha("Alice carpools with Judy"),
            redacted_at=STAMPED,
        ),
        *_stated("unsaid", "Alice carpools with Judy", "judy"),
        _version("unsaid", 2, "Nothing to add either"),
        _version("team", 1, "Alice reviews Gina", user="u2"),
        *_stated("team", "Alice reviews Gina", "gina", user="u2"),
        _stamped("team", 9, reason, user="u2"),
        _version("untimed", 1, "Alice hosts Hana"),
        *_stated("untimed", "Alice hosts Hana", "hana"),
        _stamped("untimed", 2, reason, timed=False),
        _version("again", 1, "Alice trains Ivan"),
        *_stated("again", "Alice trains Ivan", "ivan", ended=False),
        _stamped("again", 2, reason),
        _version("again", 3, "Alice trains Ivan"),
        _stamped("twice", 1, reason),
        _version("twice", 2, "Alice tutors Lena"),
        *_stated("twice", "Alice tutors Lena", "lena"),
        _stamped("twice", 3, reason),
        _version("twice", 4, "Alice tutors Mona"),
        *_stated("twice", "Alice tutors Mona", "mona"),
    ]


def _hop(*, windowed: bool = False, closure: bool = False) -> str:
    return _traverse_hop_sql(
        typed=True,
        relation_predicate="",
        validity_predicate=f"AND {interval_sql(past=True)}",
        supported=True,
        past=True,
        windowed=windowed,
        closure="out" if closure else None,
    )


WHERE = ["org = {org:String}", "namespace = {ns:String}", interval_sql(past=True)]


def _list(scan: int) -> str:
    return list_sql(WHERE, having="", sort_by="co_occur", supported=True, past=True, scan=scan)


def _oriented(scan: int) -> str:
    """A page over the forms `fwd` of one registered relation, read as stated."""
    return oriented_list_sql(
        WHERE,
        ends=[],
        backward=False,
        symmetric=False,
        min_co=False,
        sort_by="co_occur",
        supported=True,
        past=True,
        scan=scan,
    )


# Each statement that serves relations at a past time, with the column that names the
# entity a relation from alice reaches.
READS = {
    "list": (_list(0), "object"),
    "list windowed": (_list(WINDOW), "object"),
    "oriented list": (_oriented(0), "object"),
    "oriented list windowed": (_oriented(WINDOW), "object"),
    "related": (related_sql(supported=True, past=True), "neighbor"),
    "related windowed": (related_window_sql(past=True), "neighbor"),
    "hop": (_hop(), "dst"),
    "hop windowed": (_hop(windowed=True), "dst"),
    "closure hop": (_hop(closure=True), "dst"),
}
# A stamp whose reason starts with the expiry's marker, alone or before the expiry's own
# reason, and a redaction whose reason only holds the marker further on.
EXPIRED = (ANONYMIZED_REASON, f"{ANONYMIZED_REASON}|retention")
REDACTED_ONLY = f"a request|{ANONYMIZED_REASON}"


@pytest.fixture(scope="module", params=[*EXPIRED, REDACTED_ONLY])
def kept(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, str]:
    """Where the fixture's rows are kept, and the reason its stamped versions carry."""
    path = tmp_path_factory.mktemp("relations-past")
    run([*TABLES, *_rows(request.param)], "SELECT 1", path=path)
    return path, request.param


@pytest.mark.parametrize("read", sorted(READS))
def test_a_past_time_read_counts_no_link_of_a_redacted_version_or_up_to_an_anonymized_one(
    kept: tuple[Path, str], read: str
) -> None:
    # Fails when a relation read at a past time counts the link of a version at or below
    # its key's newest version an expiry anonymized, under either form of the marker and
    # with or without a redaction time on that version, counts none of a later version
    # or of another key, reads that version across two users' keys of one name, takes a
    # redaction whose reason does not start with the marker for an expiry, counts a link
    # a version below the expiry's shares with one above it, takes a key's oldest
    # anonymized version for its newest, or counts the link of a version redacted with or
    # without a reason.
    sql, column = READS[read]
    path, reason = kept
    rows = run([], sql, PARAMS, path=path)
    reached = {str(r[column]) for r in rows if r.get("ok", True) and not r.get("short")}
    # `frank` and `judy` are never served: their versions are redacted, one with a reason
    # and one with none. `cara`, `gina`, `hana`, `ivan` and `lena` are served only where
    # the stamp above them is no expiry's: it then withholds its own text alone.
    below_a_stamp = {"cara", "gina", "hana", "ivan", "lena"}
    served = {"bob", "dana", "erin", "mona"}
    assert reached == served | (set() if reason in EXPIRED else below_a_stamp)


# The versions of a linked key that holds no mark. Half of them is more than a read takes
# from the granules at the key's two ends, at this table's 128 rows a granule and at
# ClickHouse's default of 8,192 alike.
LONG = 60_000


def _long_rows() -> list[str]:
    """The key `long`: `LONG` versions, the first of which states `alice olgas olga`."""
    columns = "org, namespace, agent, user_id, session_id, memory_key, memory_id"
    columns += ", memory_type, value, content_sha256, status, version"
    text = "concat('Alice met Olga ', toString(number))"
    return [
        f"INSERT INTO loom.memory ({columns}) SELECT 'o', 'eng', 'bot', '-', '-', 'long',"
        f" '{IDS['-', 'long']}', 'fact', {text}, lower(hex(SHA256({text}))), 'active',"
        f" number + 1 FROM numbers({LONG})",
        *_stated("long", "Alice met Olga 0", "olga"),
    ]


def test_the_links_read_of_the_versions_reaches_the_marked_keys_alone(tmp_path: Path) -> None:
    # Fails when the read of the versions a link names reaches a linked key that holds no
    # mark: the `IN` over `marked` cuts it to the marked keys' granules without
    # ClickHouse's join runtime filters, so it reads the long key's versions only once an
    # expiry's stamp marks the key.
    run([*TABLES, *_rows(ANONYMIZED_REASON), *_long_rows()], "SELECT 1", path=tmp_path)
    sql, column = READS["list"]
    plain_join = {"enable_join_runtime_filters": 0}
    before, unmarked = rows_read(sql, PARAMS, path=tmp_path, settings=plain_join)
    assert "olga" in {r[column] for r in before}
    stamp = _stamped("long", LONG + 1, ANONYMIZED_REASON)
    after, marked = rows_read(sql, PARAMS, path=tmp_path, settings=plain_join, setup=[stamp])
    assert "olga" not in {r[column] for r in after}
    assert marked - unmarked > LONG // 2
