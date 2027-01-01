"""memory.search's evidence support count (`evidence_support._evidence_support_count`)
reads the live links at its hits' keys first and judges the versions of only the keys that
hold one: a page whose keys hold no link reads no `loom.memory` row, and every page counts
what the statement that judged every named memory first (`_reference_sql`) counts. One
world of the production tables, with versions across monthly partitions, labelled and
kept versions, copies and records; every statement runs on clickhouse-local, and the
counts on chDB too."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from typing import Any, NamedTuple

import pytest

from server.auth.context import current_auth
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.search import evidence_support
from server.memory.app.search.named_memories import (
    MemoryTerm,
    fill_terms,
    latest_links_sql,
    memories_sql,
    rows_term,
)
from server.memory.domain.search_types import RecordParent
from tests.unit.clickhouse_local import CLICKHOUSE, ROOT, KeptCH, ddl
from tests.unit.test_evidence_support_readable import _hit, _labels, _wire

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS, SHADOW, OTHER = "ns", "ns~derived", "other"
# The shadow's set the caller reads, another capture's set it does not, a person's kept
# set, and a removal entry the caller does not hold.
READ, UNREAD, KEPT = 7, 8, 9
REMOVED = "finance#0:default_label"
ALICE = "human:alice@x.io"

# The namespace's identities, one key each (`k<i>`), born in month `i % 6`; one in seven
# is a hot key, with a version in each later month, four more and thirty links. The last
# 300 hold no link.
IDENTITIES, MONTHS = 2000, 6
UNLINKED = 1700
# Shadow identities: the first half revise a namespace row under a label, the rest are
# the shadow's own.
DERIVED = 200


def _id(n: int, kind: int = 0) -> str:
    return f"00000000-0000-0000-{kind:04d}-{n:012d}"


def _user(i: int) -> str:
    """Every fifth identity is under its own user, the rest alice's."""
    return f"u{i}" if i % 5 == 0 else "alice"


def _revised(j: int) -> int:
    """The namespace identity the `j`th shadow identity revises under a label."""
    return 3 * j + 1


# The identities of `numbers()`, as the rows of one insert select them. Each insert keeps
# every version it writes: no merge on insert folds a key's versions into its newest.
_USERS = "if(number % 5 = 0, concat('u', toString(number)), 'alice')"
_IDS = "toUUID(concat('00000000-0000-0000-0000-', leftPad(toString(number), 12, '0')))"
_MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
    " label_set_id, reach_removed, tombstoned_at, created_at) SETTINGS optimize_on_insert = 0"
)
_LINK = (
    "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
    " evidence_id, support_type, created_at, tombstoned_at) SETTINGS optimize_on_insert = 0"
)


def _month(m: int) -> str:
    return f"toDateTime('2024-{m + 1:02d}-15 08:00:00')"


def _versions(m: int) -> str:
    """The namespace's versions written in month `m`: each identity born then, and a
    version of each older hot key."""
    return (
        f"{_MEMORY} SELECT 'o', '{NS}', 'a', {_USERS}, '-', concat('k', toString(number)),"
        f" 'semantic', 'v', {m} - number % {MONTHS} + 1, {_IDS}, 'extracted', repeat('b', 64),"
        f" concat('human:', {_USERS}, '@x.io'), 0, [], NULL, {_month(m)}"
        f" FROM numbers({IDENTITIES})"
        f" WHERE number % {MONTHS} = {m} OR (number % 7 = 0 AND number % {MONTHS} < {m})"
    )


def _newest(i: int) -> int:
    """The version the months and the four more leave identity `i` at."""
    return MONTHS - i % MONTHS + 4 if i % 7 == 0 else 1


def _row(
    namespace: str,
    i: int,
    version: int,
    *,
    key: str = "",
    memory_id: str = "",
    label: int = 0,
    removed: str = "",
    tombstoned: bool = False,
) -> str:
    """The values of one version of the row of identity `i`, or of `key` and `memory_id`
    under `i`'s user, written in the last month."""
    removals = f"['{removed}']" if removed else "[]"
    tomb = "'2024-06-20 08:00:00'" if tombstoned else "NULL"
    user = _user(i)
    return (
        f"('o', '{namespace}', 'a', '{user}', '-', '{key or f'k{i}'}', 'semantic', 'v',"
        f" {version}, '{memory_id or _id(i)}', 'extracted', '{'b' * 64}', 'human:{user}@x.io',"
        f" {label}, {removals}, {tomb}, {_month(MONTHS - 1)})"
    )


def _link(
    key: str, memory_id: str, turn: str, day: int, *, ns: str = NS, tomb: bool = False
) -> str:
    """The values of one link, or its tombstone, written on `day`."""
    stamp = f"'2024-10-{day:02d} 08:00:00'"
    return (
        f"('o', '{ns}', '{key}', '{memory_id}', '{turn}', 'extracted_from', {stamp},"
        f" {stamp if tomb else 'NULL'})"
    )


# The four more versions of each hot key, written in the last month.
HOT_VERSIONS = (
    f"{_MEMORY} SELECT 'o', '{NS}', 'a', {_USERS}, '-', concat('k', toString(number)),"
    f" 'semantic', 'v', {MONTHS} - number % {MONTHS} + arrayJoin([1, 2, 3, 4]), {_IDS},"
    f" 'extracted', repeat('b', 64), concat('human:', {_USERS}, '@x.io'), 0, [], NULL,"
    f" {_month(MONTHS - 1)} FROM numbers({IDENTITIES}) WHERE number % 7 = 0"
)
# The first half of the shadow's identities revise a namespace row under a label, READ or
# UNREAD: a tombstone in the namespace and the head in the shadow under the same identity
# and id, whose earlier versions keep their links in the namespace. The rest are the
# shadow's own, under alternate sets, with three links each.
REVISIONS = (
    f"{_MEMORY} VALUES "
    + ", ".join(
        _row(NS, _revised(j), _newest(_revised(j)) + 1, tombstoned=True)
        for j in range(DERIVED // 2)
    ),
    f"{_MEMORY} VALUES "
    + ", ".join(
        _row(SHADOW, _revised(j), _newest(_revised(j)) + 2, label=READ if j % 2 == 0 else UNREAD)
        for j in range(DERIVED // 2)
    ),
)
SHADOW_OWN = (
    f"{_MEMORY} VALUES "
    + ", ".join(
        _row(SHADOW, 1, 1, key=f"d{j}", memory_id=_id(j, 1), label=READ if j % 2 else UNREAD)
        for j in range(DERIVED // 2, DERIVED)
    ),
    f"{_LINK} SELECT 'o', '{SHADOW}', concat('d', toString(number % {DERIVED})),"
    " toUUID(concat('00000000-0000-0000-0001-', leftPad(toString(number % "
    f"{DERIVED}), 12, '0'))), generateUUIDv4(), 'extracted_from',"
    f" toDateTime('2024-10-01 08:00:00'), NULL FROM numbers({DERIVED * 3})"
    f" WHERE number % {DERIVED} >= {DERIVED // 2}",
)
# Beside them: a newer version of hot key 14 that carries a removal the caller does not
# hold; a person's kept version of 21 in the shadow with a link of its own; a link of 28
# whose latest row is a tombstone and one of 35 written again after its tombstone; and
# the deleted newest version of 2, a copy's source.
SPECIAL = (
    f"{_MEMORY} VALUES "
    + ", ".join(
        (
            _row(NS, 14, _newest(14) + 1, removed=REMOVED),
            _row(SHADOW, 21, 2, label=KEPT),
            _row(NS, 2, 2, tombstoned=True),
        )
    ),
    f"{_LINK} VALUES "
    + ", ".join(
        (
            _link("k21", _id(21), _id(21, 9), 1, ns=SHADOW),
            _link("k28", _id(28), _id(28, 9), 1),
            _link("k28", _id(28), _id(28, 9), 2, tomb=True),
            _link("k35", _id(35), _id(35, 9), 1),
            _link("k35", _id(35), _id(35, 9), 2, tomb=True),
            _link("k35", _id(35), _id(35, 9), 3),
        )
    ),
)
# Three links a linked row, in one insert, then 27 more for each hot key, in another.
LINKS = (
    f"{_LINK} SELECT 'o', '{NS}', concat('k', toString(number % {UNLINKED})),"
    f" {_IDS.replace('number', f'(number % {UNLINKED})')}, generateUUIDv4(), 'extracted_from',"
    f" toDateTime('2024-10-01 08:00:00'), NULL FROM numbers({UNLINKED * 3})",
    f"{_LINK} SELECT 'o', '{NS}', concat('k', toString(i)),"
    f" {_IDS.replace('number', 'i')}, generateUUIDv4(), 'extracted_from',"
    " toDateTime('2024-10-01 08:00:00'), NULL"
    f" FROM (SELECT (number % {UNLINKED}) AS i FROM numbers({UNLINKED * 27})) WHERE i % 7 = 0",
)
# A namespace the pages do not read, with a row and three links at every key.
BACKGROUND = (
    f"{_MEMORY} SELECT 'o', '{OTHER}', 'a', 'alice', '-', concat('k', toString(number)),"
    f" 'semantic', 'v', 1, generateUUIDv4(), 'extracted', repeat('b', 64), '{ALICE}', 0, [],"
    f" NULL, {_month(0)} FROM numbers({IDENTITIES})",
    f"{_LINK} SELECT 'o', '{OTHER}', concat('k', toString(number % {IDENTITIES})),"
    " generateUUIDv4(), generateUUIDv4(), 'extracted_from', toDateTime('2024-10-01 08:00:00'),"
    f" NULL FROM numbers({IDENTITIES * 3})",
)
# Two copies: one promoted from alice's row of `k8` to another key, and one whose source,
# alice's row of `k2`, is deleted since.
COPIES = (
    "INSERT INTO loom.shared (org, namespace, memory_key, value, memory_type, confidence,"
    " promoted_from, promotion_event, promoted_by, reversible_until, tombstoned_at, version)"
    " VALUES "
    + ", ".join(
        f"('o', '{NS}', 'copy_of_{i}', 'v', 'semantic', 1, ['o/{NS}/a/alice/-/k{i}'],"
        f" '{_id(i)}', 'explicit', '2024-11-01 00:00:00', NULL, 1)"
        for i in (8, 2)
    ),
)
# Each insert stays its own part, so a statement's rows read do not move between reads.
UNMERGED = tuple(
    f"ALTER TABLE loom.{table} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1,"
    " max_bytes_to_merge_at_min_space_in_pool = 1"
    for table in ("memory", "memory_belief_sources", "shared")
)
TABLES = (ddl("memory"), ddl("memory_belief_sources"), ddl("shared"))
WORLD = (
    *TABLES,
    *UNMERGED,
    *(_versions(m) for m in range(MONTHS)),
    HOT_VERSIONS,
    *REVISIONS,
    *SHADOW_OWN,
    *SPECIAL,
    *LINKS,
    *BACKGROUND,
    *COPIES,
)


def _copy(key: str) -> _MemorySearchHit:
    """A hit on the `loom.shared` copy `key`."""
    hit = _wire(key, source="shared")
    hit._row_identity = ("_shared", "-", "-")
    return hit


def _record(key: str, memory_id: str = "", user: str = "", agent: str = "a") -> _MemorySearchHit:
    """A typed record hit of `key` that cites `memory_id`, or names `user`'s row of its
    key under `agent` ('' for a writer that named none)."""
    hit = _wire(key, source="record")
    hit._record_parent = RecordParent(memory_id, agent, user, "-")
    return hit


def _rows(identities: Sequence[int]) -> list[_MemorySearchHit]:
    return [_hit(f"k{i}", _user(i)) for i in identities]


# Linked identities: hot keys (one in seven) and others, none the world's special rows.
HOT = [i for i in range(70, UNLINKED, 7)][:10]
PLAIN = [i for i in range(100, UNLINKED) if i % 7 and i % 3 != 1][:19]
UNLINKED_ROWS = list(range(UNLINKED, UNLINKED + 30))
# The pages: no link at any hit's key; links at every one, with a hit on a revision's head
# in the shadow; half and half; and records and copies beside five row hits.
PAGES = {
    "no_links": lambda: _rows(UNLINKED_ROWS),
    "linked": lambda: [
        *_rows(HOT),
        *_rows(PLAIN),
        _hit(f"k{_revised(0)}", _user(_revised(0)), SHADOW),
    ],
    "mixed": lambda: _rows([*HOT[:5], *PLAIN[:10], *UNLINKED_ROWS[:15]]),
    "records_and_copies": lambda: [
        _record("rec_a", memory_id=_id(3)),
        _record("rec_b", memory_id=_id(140)),
        _record("k11", user="alice", agent=""),
        _copy("copy_of_8"),
        _copy("copy_of_2"),
        *_rows([14, 21, 28, 35, 101]),
    ],
}
OWN = ReadFilters(scope="own_user", user_id="alice", session_id=None)
UNHELD = {NS: (REMOVED,)}
READS = LabelScope(targets=(NS,), unheld=UNHELD, shadows={SHADOW: (READ,)})


class Scope(NamedTuple):
    """The caller's labels, the read scope its token is bound to, and whether its search
    asks for alice's and agent a's rows alone."""

    labels: LabelScope
    filters: ReadFilters | None = None
    asked: bool = False


# No set of the shadow; the set READ; READ under a token that reads alice's rows alone;
# READ on the rows the caller wrote alone; and READ for a search of alice's and a's rows.
SCOPES = {
    "no_set": Scope(LabelScope(targets=(NS,), unheld=UNHELD)),
    "reads_set": Scope(READS),
    "own_user": Scope(READS, OWN),
    "own_rows": Scope(
        LabelScope(
            targets=(NS,), unheld=UNHELD, own_only={SHADOW: frozenset({READ})}, own_actor=ALICE
        )
    ),
    "asked": Scope(READS, asked=True),
}


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    return KeptCH(tmp_path_factory.mktemp("world"), *WORLD)


class _Sent:
    """The statements a count sends over `ch`, with their parameters."""

    def __init__(self, ch: Any) -> None:
        self.ch = ch
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await self.ch.query_all(sql, params)


def _reference_sql(
    by_key: Sequence[MemoryTerm],
    cited: Sequence[MemoryTerm],
    copied: Sequence[MemoryTerm],
    in_scope: str,
) -> str:
    """The statement that judged every memory the hits name first and then read the links
    of their keys, each tested against the memories it read: the oracle of the count."""
    served: list[str] = []
    if by_key or cited:
        hit_names = """
                    WHERE name IN {names:Array(Array(String))}"""
        served.append(evidence_support._served_sql([*by_key, *cited], in_scope, where=hit_names))
    if copied:
        served.append(f"""
                    SELECT name[1] AS link_name, memory_key, mid
                    FROM ({memories_sql(copied, in_scope, named=True, live=True)}
                    )""")
    return f"""
        WITH (
            SELECT groupUniqArray((link_name, memory_key, mid))
            FROM ({" UNION ALL ".join(served)}
            )
        ) AS served
        SELECT count() AS n
        FROM ({latest_links_sql(evidence_support._LINK_COLUMNS, evidence_support._LINKS_OF_SERVED)}
        )
        WHERE NOT tombstoned AND has(served, (namespace, memory_key, link_memory))
    """


@contextmanager
def _scoped(monkeypatch: pytest.MonkeyPatch, scope: Scope) -> Iterator[MemorySearchInput]:
    """The search `scope` sends, under its labels and read scope."""
    _labels(monkeypatch, scope.labels)
    bound = read_filters_bound(current_auth(), scope.filters) if scope.filters else nullcontext()
    with bound:
        if scope.asked:
            yield MemorySearchInput(org="o", namespace=NS, query="q", user_id="alice", agent="a")
        else:
            yield MemorySearchInput(org="o", namespace=NS, query="q")


async def _sent(
    monkeypatch: pytest.MonkeyPatch,
    ch: Any,
    page: str,
    scope: str = "reads_set",
    *,
    reference: bool = False,
) -> tuple[int, str, dict[str, Any]]:
    """The count of `page` under `scope`, and the one statement it sent: the count's own,
    or with `reference` the oracle's, built of the same terms and parameters."""
    sent = _Sent(ch)
    with monkeypatch.context() as patch, _scoped(patch, SCOPES[scope]) as search:
        patch.setattr(evidence_support, "get_client", lambda: sent)
        if reference:
            patch.setattr(evidence_support, "_support_sql", _reference_sql)
        n = await evidence_support._evidence_support_count(search, PAGES[page]())
    [(sql, params)] = sent.sent
    return n, sql, params


# The rows of one granule of `loom.memory`, the fewest a read of it reads. A statement that
# reads none still reads the one row of `system.one` of each select that names no table.
GRANULE = int(ddl("memory").split("index_granularity = ", 1)[1].split(",", 1)[0])


def _link_read(identities: Sequence[int]) -> tuple[str, dict[str, Any]]:
    """The read of the links at the keys of the namespace's `identities`, alone."""
    sql = (
        "SELECT count() FROM loom.memory_belief_sources"
        " WHERE org = 'o' AND (namespace, memory_key) IN {pairs:Array(Tuple(String, String))}"
    )
    return sql, {"pairs": [(NS, f"k{i}") for i in identities]}


async def test_a_page_whose_keys_hold_no_link_reads_no_memory_row(
    monkeypatch: pytest.MonkeyPatch, world: KeptCH
) -> None:
    """A page of thirty rows whose keys hold no link, in a namespace whose other keys hold
    links, counts 0 and reads the rows the read of the links at its keys alone reads, and
    no granule of `loom.memory`. Fails when the count judges the hits' versions before it
    reads a link."""
    n, sql, params = await _sent(monkeypatch, world, "no_links")
    assert n == 0
    links = world.rows_read(*_link_read(UNLINKED_ROWS))
    assert links <= world.rows_read(sql, params) < links + GRANULE


async def test_a_page_judges_versions_only_at_keys_that_hold_a_live_link(
    monkeypatch: pytest.MonkeyPatch, world: KeptCH
) -> None:
    """A page of fifteen linked rows and fifteen whose keys hold no link reads the links at
    its keys and the versions of the linked half alone. Fails when the count also reads the
    versions of the unlinked half."""
    n, sql, params = await _sent(monkeypatch, world, "mixed")
    assert n > 0
    linked = [*HOT[:5], *PLAIN[:10]]
    alone: dict[str, Any] = {"org": "o"}
    rows = [("a", _user(i), "-", f"k{i}") for i in linked]
    linked_half = fill_terms(memories_sql([rows_term(rows, alone)], ""), READS, alone)
    links = world.rows_read(*_link_read([*linked, *UNLINKED_ROWS[:15]]))
    assert world.rows_read(sql, params) < links + world.rows_read(linked_half, alone) + GRANULE


async def test_a_linked_page_reads_no_more_than_the_statement_before(
    monkeypatch: pytest.MonkeyPatch, world: KeptCH
) -> None:
    """A page whose keys all hold links reads no granule more than the statement that
    judged the memories first."""
    _, sql, params = await _sent(monkeypatch, world, "linked")
    _, before, before_params = await _sent(monkeypatch, world, "linked", reference=True)
    assert world.rows_read(sql, params) < world.rows_read(before, before_params) + GRANULE


# The pages under which a count is nonzero: every page but `no_links`.
COUNTED = {page for page in PAGES if page != "no_links"}


async def _counts_alike(monkeypatch: pytest.MonkeyPatch, ch: Any, page: str, scope: str) -> None:
    n, _, _ = await _sent(monkeypatch, ch, page, scope)
    before, _, _ = await _sent(monkeypatch, ch, page, scope, reference=True)
    assert n == before
    assert (n > 0) == (page in COUNTED)


@pytest.mark.parametrize("scope", sorted(SCOPES))
@pytest.mark.parametrize("page", sorted(PAGES))
async def test_every_page_counts_what_the_statement_before_counted(
    monkeypatch: pytest.MonkeyPatch, world: KeptCH, page: str, scope: str
) -> None:
    """Every page, under each label scope, narrowed token and search filter, counts what
    the statement that judged every named memory first counts, and a page that holds a
    link the scope serves counts it. Fails when the key prune drops a memory a live link
    counts for, or keeps one whose newest version the scope leaves out."""
    await _counts_alike(monkeypatch, world, page, scope)


# chDB opens one engine a process, so it runs in a child of its own, behind the Lite
# harness's ClickHouse HTTP shim.
_SHIM = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from tests.integration._lite_server import ChdbHttpShim
    shim = ChdbHttpShim(Path(sys.argv[1]), user="loom", password="pw").start()
    print(shim.port, flush=True)
    sys.stdin.read()
    shim.stop()
    """
)


class _Http:
    """The reads of a clickhouse-connect client, as the count sends them."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        return list(self.client.query(sql, parameters=params).named_results())


@pytest.fixture(scope="module")
def chdb_world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Http]:
    """The world on chDB, Loom Lite's engine, where its module is installed."""
    pytest.importorskip("chdb")
    import clickhouse_connect

    child = subprocess.Popen(
        [sys.executable, "-c", _SHIM, str(tmp_path_factory.mktemp("chdb"))],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert child.stdout is not None and child.stdin is not None
    try:
        port = int(child.stdout.readline())
        client = clickhouse_connect.get_client(
            host="127.0.0.1", port=port, username="loom", password="pw"
        )
        for statement in ("CREATE DATABASE IF NOT EXISTS loom", *WORLD):
            client.command(statement)
        yield _Http(client)
        client.close()
    finally:
        child.stdin.close()
        child.wait(timeout=60)


@pytest.mark.parametrize("scope", sorted(SCOPES))
@pytest.mark.parametrize("page", sorted(PAGES))
async def test_every_page_counts_what_the_statement_before_counted_on_chdb(
    monkeypatch: pytest.MonkeyPatch, chdb_world: _Http, page: str, scope: str
) -> None:
    """The same on chDB: a scalar of the statement reads an earlier one there too."""
    await _counts_alike(monkeypatch, chdb_world, page, scope)
