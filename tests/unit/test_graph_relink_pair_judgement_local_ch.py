"""The relink pass's judgement of a page's pairs (`projections.pairs_held_by_key`) on
clickhouse-local against the production tables. A page names a few rows of hub keys: keys
that name pairs thousands of other keys name too, and that hold rows in many sessions. The
judgement answers which pairs those rows hold by their key's link alone. It tests the own
links of the page's rows and reads the key links of the page's keys, and it reads every
row link of the page's pairs."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from server.memory.app import projections
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

GRANULE = 64
# Keys of the smaller namespace; the larger holds twice as many and the same page.
KEYS = {"small": 4000, "large": 8000}
# Each key of the page also holds a row in each of this many sessions, twice as many in
# the larger namespace: a key's rows spread over the sessions and users that write it.
SESSIONS = {"small": 100, "large": 200}
# Every third key names the eight hub pairs; every key names twenty pairs of its own.
HUBS = [(f"h{i}", "hub") for i in range(8)]
OWN = 20
_TABLES = ("memory", "memory_versions", "entity_edge_memories", "entity_edge_rows")
# When rows started to be linked to edges, and when the stored rows were first written.
APPLIED = "2031-01-01 00:00:00"
BEFORE, WRITTEN, LATER, SEEN = (
    "2030-12-01 00:00:00",
    "2031-02-01 00:00:00",
    "2031-03-01 00:00:00",
    "2031-04-01 00:00:00",
)
# The page: a row of session 'later' of each of these keys. None has an edge link of its
# own but the row of `MINE`, which links a pair at its current value.
PRE = (0, 3, 6)  # hub keys, first written before rows were linked
MINE = 9  # a hub key, first written before, with a link of its own
AFTER = tuple(range(12, 42, 3))  # hub keys, first written after their key links
NEWER = (1, 2, 4, 5)  # keys whose links to h0 and h1 were seen after their first write
# The one row of a NEWER key that links h0, at its value.
LINKS_H0 = 1
PAGE = (*PRE, MINE, *AFTER, *NEWER)
# The hub pairs, two pairs of a PRE key's own and one of a key with no row on the page.
PAIRS = [*HUBS, ("o0-0", "x"), ("o0-1", "x"), ("o7-0", "x")]


def _id(namespace: str, session: str, key: str = "number") -> str:
    """SQL for the id of the row of key `k<key>` and `session` (SQL)."""
    return f"reinterpretAsUUID(MD5(concat('{namespace}', '/', {session}, '/', toString({key}))))"


def _sha(session: str, key: str = "number") -> str:
    """SQL for the value hash of the row of key `k<key>` and `session` (SQL)."""
    return f"hex(SHA256(concat({session}, '/', toString({key}))))"


def _rows(table: str, namespace: str, session: str, numbers: str, at: str) -> str:
    """Insert into `table` (loom.memory or its versions) a row of key `k<number>` and
    `session` (SQL) for each number of `numbers`, written at `at`."""
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, version, content_sha256, created_at, updated_at)"
        f" SELECT 'acme', '{namespace}', 'bot', 'u', {session}, concat('k', toString(number)),"
        f" {_id(namespace, session)}, 'fact', 'v', 1, {_sha(session)}, '{at}', '{at}'"
        f" FROM {numbers}"
    )


def _key_links(namespace: str, pairs: str, numbers: str, at: str) -> str:
    """Insert the key links of `k<key>` to (`pair_a`, `pair_b`) for each number of
    `numbers`, seen at `at`; `pairs` selects `key, pair_a, pair_b` of a number."""
    return (
        "INSERT INTO loom.entity_edge_memories (org, namespace, entity_a, entity_b,"
        f" memory_key, seen_at) SELECT 'acme', '{namespace}', pair_a, pair_b,"
        f" concat('k', toString(key)), '{at}' FROM (SELECT {pairs} FROM {numbers})"
    )


def _row_links(namespace: str, session: str, pairs: str, numbers: str) -> str:
    """Insert the links of the row of `k<key>` and `session` (SQL) to (`pair_a`,
    `pair_b`), at its value, for each number of `numbers`."""
    return (
        "INSERT INTO loom.entity_edge_rows (org, namespace, memory_id, user_id,"
        " content_sha256, entity_a, entity_b, agent, session_id, memory_key)"
        f" SELECT 'acme', '{namespace}', id, 'u', sha, pair_a, pair_b, 'bot', {session},"
        f" concat('k', toString(key)) FROM (SELECT {pairs}, {_id(namespace, session, 'key')}"
        f" AS id, {_sha(session, 'key')} AS sha FROM {numbers})"
    )


_OWN_PAIRS = (
    f"intDiv(number, {OWN}) AS key, concat('o', toString(key), '-', toString(number % {OWN}))"
    " AS pair_a, 'x' AS pair_b"
)
_HUB_PAIRS = (
    "intDiv(number, 8) AS key, concat('h', toString(number % 8)) AS pair_a, 'hub' AS pair_b"
)


def _seed(namespace: str, keys: int, sessions: int) -> list[str]:
    """The inserts of `keys` keys and their rows in `namespace`, of the page, and of a row
    of each of the page's keys in each of `sessions` sessions."""
    hub_numbers = f"numbers({keys * 8}) WHERE intDiv(number, 8) % 3 = 0"
    own_numbers = f"numbers({keys * OWN})"
    newer = f"numbers(2 * {len(NEWER)})"
    newer_pairs = (
        f"arrayElement({list(NEWER)}, intDiv(number, 2) + 1) AS key,"
        " concat('h', toString(number % 2)) AS pair_a, 'hub' AS pair_b"
    )
    # The page's keys in each session, a session's key as `number`.
    session = "concat('s', toString(s))"
    of_sessions = (
        f"(SELECT arrayElement({list(PAGE)}, i % {len(PAGE)} + 1) AS number,"
        f" intDiv(i, {len(PAGE)}) AS s FROM (SELECT number AS i FROM"
        f" numbers({sessions * len(PAGE)})))"
    )

    def page(numbers: tuple[int, ...]) -> str:
        return f"numbers(100) WHERE number IN ({', '.join(map(str, numbers))})"

    return [
        # Each key's row, linking each pair its key names at its value.
        _rows("memory", namespace, "'-'", f"numbers({keys})", WRITTEN),
        _rows("memory_versions", namespace, "'-'", f"numbers({keys})", WRITTEN),
        _key_links(namespace, _OWN_PAIRS, own_numbers, WRITTEN),
        _key_links(namespace, _HUB_PAIRS, hub_numbers, WRITTEN),
        _row_links(namespace, "'-'", _OWN_PAIRS, own_numbers),
        _row_links(namespace, "'-'", _HUB_PAIRS, hub_numbers),
        # The page's rows: written later, some first written before rows were linked.
        _rows("memory", namespace, "'later'", page(PAGE), LATER),
        _rows("memory_versions", namespace, "'later'", page((*PRE, MINE)), BEFORE),
        _rows("memory_versions", namespace, "'later'", page((*AFTER, *NEWER)), LATER),
        _row_links(
            namespace,
            "'later'",
            f"number AS key, 'o{MINE}-0' AS pair_a, 'x' AS pair_b",
            page((MINE,)),
        ),
        # Links to h0 and h1 of keys that named neither, seen after the page's rows were
        # written; one row of those keys links h0.
        _key_links(namespace, newer_pairs, newer, SEEN),
        _row_links(
            namespace, "'-'", "number AS key, 'h0' AS pair_a, 'hub' AS pair_b", page((LINKS_H0,))
        ),
        # A row of each of the page's keys in each session, linking one pair of its key's
        # own that no other key names.
        _rows("memory", namespace, session, of_sessions, WRITTEN),
        _row_links(
            namespace,
            session,
            f"number AS key, s, concat('o', toString(key), '-', toString(s % {OWN})) AS pair_a,"
            " 'x' AS pair_b",
            of_sessions,
        ),
    ]


@pytest.fixture(scope="module")
def kept(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Both namespaces in one database, each table merged into one part a month."""
    path = tmp_path_factory.mktemp("relink-pair-judgement")
    setup = [
        re.sub(r"index_granularity = \d+", f"index_granularity = {GRANULE}", ddl(table))
        for table in _TABLES
    ]
    setup += [
        "CREATE TABLE loom._migrations (filename String, applied_at DateTime)"
        " ENGINE = MergeTree ORDER BY filename",
        f"INSERT INTO loom._migrations VALUES ('{projections.EDGE_ROW_LINKS_MIGRATION}',"
        f" '{APPLIED}')",
    ]
    for namespace, keys in KEYS.items():
        setup += _seed(namespace, keys, SESSIONS[namespace])
    setup += [f"OPTIMIZE TABLE loom.{table} FINAL" for table in _TABLES]
    run(setup, "SELECT 1", path=path)
    return path


class Measured:
    """A client over the database kept under `path` that adds up the rows its statements
    read, in one-granule blocks."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.read = 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows, read = rows_read(sql, params, path=self.path, settings={"max_block_size": GRANULE})
        self.read += read
        return rows


def _page(namespace: str) -> dict[int, str]:
    """The ids of the page's rows in `namespace`, by key number."""
    later = _id(namespace, "'later'")
    found = run(
        [],
        f"SELECT number AS key, toString({later}) AS id FROM numbers(100)"
        f" WHERE number IN ({', '.join(map(str, PAGE))})",
    )
    return {int(r["key"]): str(r["id"]) for r in found}


async def _judged(path: Path, namespace: str) -> tuple[set[tuple[str, str, str]], int]:
    """What the judgement of the page answers in `namespace`, and the rows it read."""
    ch = Measured(path)
    held = await projections.pairs_held_by_key(
        ch, org="acme", namespace=namespace, pairs=PAIRS, rows=sorted(_page(namespace).values())
    )
    return held, ch.read


@pytest.mark.parametrize("namespace", sorted(KEYS))
async def test_the_page_judgement_holds_pairs_by_key_for_rows_with_no_link_of_their_own(
    kept: Path, namespace: str
) -> None:
    held, _ = await _judged(kept, namespace)

    # A row first written before rows were linked holds every pair its key names. A row
    # whose key's link is newer than its value holds each pair no row of its key links.
    # A row with a link of its own, or written after its key's links, holds none.
    row = _page(namespace)
    expected = {(row[key], *pair) for key in PRE for pair in HUBS}
    expected |= {(row[0], "o0-0", "x"), (row[0], "o0-1", "x")}
    expected |= {(row[key], "h1", "hub") for key in NEWER}
    expected |= {(row[key], "h0", "hub") for key in NEWER if key != LINKS_H0}
    assert held == expected


async def test_the_page_judgement_reads_the_own_links_of_its_rows_and_the_key_links_of_its_keys(
    kept: Path,
) -> None:
    # Fails when the judgement tests the own links of every row of the page's keys, whose
    # sessions double with the namespace here, or reads the key links of every key that
    # names a pair of the page, which a hub pair's keys span. Either read grows nearly as
    # fast as the namespace.
    _, small = await _judged(kept, "small")
    _, large = await _judged(kept, "large")

    (links,) = run(
        [],
        "SELECT toUInt64(count()) AS n FROM loom.entity_edge_rows WHERE namespace = 'large'",
        path=kept,
    )
    # The read still grows with the links of the page's pairs, which `rowed` reads whole.
    # In production `keyed` also reads the whole of those pairs' key links, which fill a
    # granule or two that the page's keys cannot skip. All four tables take a granule of
    # 64 rows here, the memory tables' 128 included: at the link tables' 8192, tables this
    # small fill a few granules, and every read of them would take them whole.
    assert large < 1.5 * small, (small, large)
    assert large < int(links["n"]) / 2, (large, links)
