"""The reads a person erasure judges and counts derived rows by, run as real SQL on
clickhouse-local: the unredacted versions of many memories and the revisions of many
documents below their bounds, a page at a time (or their numbers alone), the census of
an erased key bound to the version that ended its judged head, the wait rows of held
derived documents, counted and named, and main's rows of the documents a content shard
waited on, read by the shard's keys, the rows whose label set carries one of the
person's items, and what each read of the documents built from the items and of the
memory edges into them reads.

A defect these fail on: a redacted version judged again, a document revision read at or
past its bound, an older copy of a revision read instead of its newest, a key's bound
paired with another key, a later write counted as residue, a judged head that is still
live passing the census, a wait row read through a text alias of its erasure id, a
labelled row found by a label set id another shadow holds, or found only by its head and
so lost once a merge folds its older versions, a document's link into a mirror read
past its tombstone, from another kind, document, mirror or org, or cut at a page, or a
read of the documents built from the items or of the memory edges into them that reads
every edge before its cursor or past its limit."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.erasure.store import derived_rows, hold_waits
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.document_links import target_key
from server.knowledge.store import legal_holds as holds_store
from server.memory.domain.lineage import MemoryKey
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, rows_read, run, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
A: MemoryKey = ("wiki", "bot", "-", "-", "notes/a")  # erased: its judged head ended by a tombstone
B: MemoryKey = ("wiki", "bot", "-", "-", "notes/b")  # its judged head still live
C: MemoryKey = ("wiki", "bot", "-", "-", "notes/c")  # one version redacted
D: MemoryKey = ("wiki", "bot", "-", "-", "notes/d")  # erased and redacted, then written again
_IDS = {A: 1, B: 2, C: 3, D: 4}


def _row(key: MemoryKey, version: int, value: str, *, tomb: bool, redacted: bool) -> str:
    ns, agent, user_id, session_id, memory_key = key
    memory_id = f"00000000-0000-4000-8000-00000000000{_IDS[key]}"
    return (
        f"('{ORG}', '{ns}', '{agent}', '{user_id}', '{session_id}', '{memory_key}',"
        f" 'semantic', '{value}', [], {version}, '{memory_id}',"
        f" '{'tombstoned' if tomb else 'active'}',"
        f" {'now()' if tomb else 'NULL'}, {'now()' if redacted else 'NULL'})"
    )


_COLUMNS = (
    "(org, namespace, agent, user_id, session_id, memory_key, memory_type, value, tags,"
    " version, memory_id, status, tombstoned_at, redacted_at)"
)
_HISTORY = f"INSERT INTO loom.memory_versions {_COLUMNS} VALUES " + ", ".join(
    [
        _row(A, 100, '"Decided: ship"', tomb=False, redacted=False),
        _row(A, 200, '"Decided: later"', tomb=False, redacted=False),
        _row(C, 100, "", tomb=False, redacted=True),
        _row(D, 100, "", tomb=False, redacted=True),
        _row(D, 200, "", tomb=True, redacted=True),
    ]
)
_HEADS = f"INSERT INTO loom.memory {_COLUMNS} VALUES " + ", ".join(
    [
        _row(A, 300, '"Decided: later"', tomb=True, redacted=False),
        _row(B, 100, '"text b"', tomb=False, redacted=False),
        _row(C, 200, '"text c"', tomb=False, redacted=False),
        _row(D, 300, '"a new note"', tomb=False, redacted=False),
    ]
)
# One insert each: a ReplacingMergeTree insert keeps only the newest row of a key it holds,
# as a merge does later.
_DOCUMENTS = [
    "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
    f" revision) VALUES ('acme', '{ns}', '{uri}', 'Notes', '{text}', {version}, {revision})"
    for ns, uri, text, version, revision in (
        ("wiki", "wiki://acme/a", "one", 10, 1),
        ("wiki", "wiki://acme/a", "one fixed", 11, 1),
        ("wiki", "wiki://acme/a", "two", 20, 2),
        ("wiki", "wiki://acme/a", "three", 30, 3),
        ("wiki", "wiki://acme/b", "b one", 10, 1),
        ("wiki", "wiki://acme/b", "b two", 20, 2),
        ("other", "wiki://acme/a", "elsewhere", 10, 1),
    )
]


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    """The rows above, kept apart: a merge would fold a key's versions into its newest
    (a setting, as `SYSTEM STOP MERGES` ends with its local process)."""
    tables = ("memory", "memory_versions", "documents")
    return KeptCH(
        tmp_path,
        *(ddl(t) for t in tables),
        *(
            f"ALTER TABLE loom.{t} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
            for t in tables
        ),
        _HISTORY,
        _HEADS,
        *_DOCUMENTS,
    )


async def test_the_census_counts_an_erased_key_up_to_the_version_that_ended_it(
    ch: KeptCH,
) -> None:
    # A: its three versions up to the tombstone still hold text. B: its live head holds
    # text and is no tombstone. D: nothing up to its tombstone; its later write is not
    # the erasure's.
    ends = [(A, 300), (B, 100), (D, 200)]
    assert await derived_rows.erased_left(ORG, ends, ch=ch) == 3 + 2  # type: ignore[arg-type]
    assert await derived_rows.erased_left(ORG, [(D, 200)], ch=ch) == 0  # type: ignore[arg-type]
    # Bound to its later write instead, D counts that write and its live head.
    assert await derived_rows.erased_left(ORG, [(D, 300)], ch=ch) == 2  # type: ignore[arg-type]


async def test_the_unredacted_versions_of_many_memories_are_read_a_page_at_a_time(
    ch: KeptCH,
) -> None:
    pages = [p async for p in derived_rows.stored_versions(ORG, {A, C}, limit=2, ch=ch)]  # type: ignore[arg-type]
    read = [(k[4], v.version, v.tombstoned) for p in pages for k, v in p]
    assert read == [
        ("notes/a", 100, False),
        ("notes/a", 200, False),
        ("notes/a", 300, True),
        ("notes/c", 200, False),
    ]
    assert [len(p) for p in pages] == [2, 2]
    assert pages[0][0][1].value == '"Decided: ship"'
    # A key decided after its first page is read no further.
    keys = {A, C}
    decided: list[tuple[str, int]] = []
    async for page in derived_rows.stored_versions(ORG, keys, limit=2, ch=ch):  # type: ignore[arg-type]
        decided += [(k[4], v.version) for k, v in page]
        keys.discard(A)
    assert decided == [("notes/a", 100), ("notes/a", 200), ("notes/c", 200)]
    # What superseded a judged head: the oldest version above it.
    above = await derived_rows.version_above(ORG, A, 200, ch=ch)  # type: ignore[arg-type]
    assert above is not None and (above.version, above.tombstoned) == (300, True)
    assert await derived_rows.version_above(ORG, A, 300, ch=ch) is None  # type: ignore[arg-type]


async def test_the_revisions_of_many_documents_are_read_below_each_bound(ch: KeptCH) -> None:
    below = {"wiki://acme/a": 3, "wiki://acme/b": 2}
    pages = [
        p
        async for p in derived_rows.revisions_below(ORG, "wiki", below, limit=2, ch=ch)  # type: ignore[arg-type]
    ]
    read = [(u, v.revision, v.texts) for p in pages for u, v in p]
    assert read == [
        ("wiki://acme/a", 1, ("Notes", "one fixed")),
        ("wiki://acme/a", 2, ("Notes", "two")),
        ("wiki://acme/b", 1, ("Notes", "b one")),
    ]


async def test_the_revision_numbers_of_many_documents_are_read_below_each_bound(
    ch: KeptCH,
) -> None:
    """A release's read of a revised document's revisions up to the judged one: the
    numbers once each, never one at or past a bound or of another namespace."""
    below = {"wiki://acme/a": 3, "wiki://acme/b": 1, "wiki://acme/none": 5}
    assert await derived_rows.revision_numbers_below(ORG, "wiki", below, ch=ch) == {  # type: ignore[arg-type]
        "wiki://acme/a": [1, 2],
    }


ERASURE = "00000000-0000-4000-8000-0000000000e1"
OTHER = "00000000-0000-4000-8000-0000000000e2"
_WAITS = f"""
INSERT INTO loom.erasure_hold_waits
  (org, namespace, erasure_id, source_uri, source_name, scope_type, reference, hold_ids,
   turns, state, version, decision_keys)
VALUES
  ('acme', 'wiki', '{ERASURE}', 'wiki://acme/a', '', 'speaker_derived', '', [7], 0,
   'waiting', 1, ['revision:3']),
  ('acme', 'wiki', '{ERASURE}', 'wiki://acme/b', '', 'speaker_derived', '', [7], 0,
   'done', 1, ['kept', 'revision:2']),
  ('acme', 'wiki', '{ERASURE}', 'wiki://acme/c', '', 'speaker_derived_scrub', '', [7], 0,
   'waiting', 1, ['revision:1']),
  ('acme', 'eng', '{ERASURE}', 'zoom://acme/planning', '', 'speaker', '', [7], 2,
   'waiting', 1, []),
  ('acme', 'wiki', '{OTHER}', 'wiki://acme/d', '', 'speaker_derived', '', [7], 0,
   'waiting', 1, ['revision:1']),
  ('acme', 'wiki', '{ERASURE}', 'wiki://acme/e', '', 'speaker_derived', '', [7], 0,
   'waiting', 1, ['revision:1', 'per_item:mirror-x']),
  ('acme', 'wiki', '{ERASURE}', 'wiki://acme/f', '', 'speaker_derived', '', [7], 0,
   'waiting', 1, ['revision:1']),
  ('acme', 'wiki', '{ERASURE}', 'wiki://acme/f', '', 'speaker_derived', '', [7], 0,
   'done', 2, ['revision:1']),
  ('acme', 'wiki', '{ERASURE}', 'wiki://acme/g', '', 'speaker_derived', '', [7], 0,
   'waiting', 1, ['revision:4'])
"""


async def test_the_wait_rows_of_derived_documents_are_counted_and_named_by_erasure(
    tmp_path: Path,
) -> None:
    """The erasure ids bound are UUIDs and filter the column, not a text alias of it. A
    row is counted at its latest version, in one group by its state, its kept mark and its
    per-item key, never a scrub's, another scope type's or another erasure's; the waiting
    ones are named by address, `limit` at most, never a per-item one or one done."""
    ch = KeptCH(tmp_path, ddl("erasure_hold_waits"), _WAITS)
    groups = await hold_waits.derived_wait_counts(
        ORG,
        [ERASURE],
        kept="kept",
        per_item="per_item:",
        ch=ch,  # type: ignore[arg-type]
    )
    assert [
        (g["erasure_id"], g["namespace"], bool(g["done"]), bool(g["kept"]), g["per_item"], g["n"])
        for g in groups
    ] == [
        (ERASURE, "wiki", False, False, "", 2),
        (ERASURE, "wiki", False, False, "per_item:mirror-x", 1),
        (ERASURE, "wiki", True, False, "", 1),
        (ERASURE, "wiki", True, True, "", 1),
    ]
    first = await hold_waits.derived_waiting(
        ORG,
        ERASURE,
        ["wiki", "eng"],
        per_item="per_item:",
        limit=1,
        ch=ch,  # type: ignore[arg-type]
    )
    assert first == [("wiki", "wiki://acme/a")]
    every = await hold_waits.derived_waiting(
        ORG,
        ERASURE,
        ["wiki", "eng"],
        per_item="per_item:",
        limit=10,
        ch=ch,  # type: ignore[arg-type]
    )
    assert every == [("wiki", "wiki://acme/a"), ("wiki", "wiki://acme/g")]


async def test_the_rows_a_content_shards_waits_are_compared_with_are_read_by_their_keys(
    tmp_path: Path,
) -> None:
    """Main's rows of the documents a content shard waited on are read by the shard's keys
    of their addresses, any scope and state, at their latest version, and a hold's view
    reads the waiting ones alone; a done row of a
    document whose shard wait still waits is left out of the derived counts, in its own
    namespace alone."""
    ch = KeptCH(tmp_path, ddl("erasure_hold_waits"), _WAITS)
    a, f, d = (doc_address(f"wiki://acme/{n}") for n in "afd")
    rows = await hold_waits.wait_states(
        ORG,
        [ERASURE, OTHER],
        ["wiki"],
        {a, f, d, doc_address("zoom://acme/planning")},
        ch=ch,  # type: ignore[arg-type]
    )
    assert sorted(rows) == [
        (ERASURE, "wiki", "wiki://acme/a", True),
        (ERASURE, "wiki", "wiki://acme/f", False),
        (OTHER, "wiki", "wiki://acme/d", True),
    ]
    waiting = await holds_store.waiting_addresses(
        ORG,
        [ERASURE, OTHER],
        ["wiki"],
        {a, f, d},
        ch=ch,  # type: ignore[arg-type]
    )
    assert waiting == {("wiki", ERASURE, "wiki://acme/a"), ("wiki", OTHER, "wiki://acme/d")}
    groups = await hold_waits.derived_wait_counts(
        ORG,
        [ERASURE],
        kept="kept",
        per_item="per_item:",
        held_apart=[("wiki", f), ("eng", doc_address("wiki://acme/b"))],
        ch=ch,  # type: ignore[arg-type]
    )
    assert [
        (g["namespace"], bool(g["done"]), bool(g["kept"]), g["per_item"], g["n"]) for g in groups
    ] == [
        ("wiki", False, False, "", 2),
        ("wiki", False, False, "per_item:mirror-x", 1),
        ("wiki", True, True, "", 1),
    ]


def _labelled(org: str, key: MemoryKey, version: int, label_set_id: int) -> str:
    ns, agent, user_id, session_id, memory_key = key
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, tags, version, label_set_id) VALUES"
        f" ('{org}', '{ns}', '{agent}', '{user_id}', '{session_id}', '{memory_key}',"
        f" 'semantic', '\"Decided: ship\"', [], {version}, {label_set_id})"
    )


async def test_the_rows_whose_label_carries_an_item_are_read_a_page_at_a_time(
    tmp_path: Path,
) -> None:
    """A row is found by any stored version that carries an asked set in its own shadow,
    once, past every page, also once a merge has folded its head's older versions away;
    the extractor's decisions, another shadow's row under the same label set id and
    another org's are not."""
    eng, ops = "eng~derived", "ops~derived"
    relabelled: MemoryKey = (eng, "bot", "-", "-", "notes/a")  # its head carries no set
    plain: MemoryKey = (eng, "bot", "-", "-", "notes/b")
    decision: MemoryKey = (eng, "loom-decisions", "-", "-", "notes/c")
    elsewhere: MemoryKey = (ops, "bot", "-", "-", "notes/d")  # 41, asked in eng only
    other: MemoryKey = (ops, "bot", "-", "-", "notes/e")
    ch = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        view("memory_versions_mv"),
        _labelled(ORG, relabelled, 1, 41),
        _labelled(ORG, relabelled, 2, 0),
        _labelled(ORG, plain, 1, 41),
        _labelled(ORG, plain, 2, 41),
        _labelled(ORG, decision, 1, 41),
        _labelled(ORG, elsewhere, 1, 41),
        _labelled(ORG, other, 1, 42),
        _labelled("globex", plain, 1, 41),
        "OPTIMIZE TABLE loom.memory FINAL",
    )
    heads = await ch.query_all(
        "SELECT label_set_id FROM loom.memory WHERE memory_key = 'notes/a'", {}
    )
    assert heads == [{"label_set_id": 0}]  # merged: only the head is left there
    found = await derived_rows.labelled_keys(ORG, [(ops, 42), (eng, 41)], limit=2, ch=ch)  # type: ignore[arg-type]
    assert found == [(relabelled, 41), (plain, 41), (other, 42)]
    assert await derived_rows.labelled_keys(ORG, [(eng, 9)], ch=ch) == []  # type: ignore[arg-type]


MIRROR = "acl-0123456789abcdef01234567"
OTHER_MIRROR = "acl-fedcba9876543210fedcba98"


def _link(
    org: str,
    uri: str,
    edge: int,
    target: tuple[str, str],
    *,
    kind: str = "derived_from",
    version: int = 1,
    tombstoned: bool = False,
) -> str:
    return (
        "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
        " declared_by, target_namespace, target_uri, state, tombstoned_at, version) VALUES"
        f" ('{org}', 'wiki', '{uri}', '{kind}', '00000000-0000-4000-8000-0000000000{edge:02d}',"
        f" 'field', '{target[0]}', '{target[1]}', 'live',"
        f" {'now()' if tombstoned else 'NULL'}, {version})"
    )


async def test_the_links_of_found_documents_into_a_mirror_are_read_a_page_at_a_time(
    tmp_path: Path,
) -> None:
    """Each live `derived_from` link an asked document declares into an asked mirror, past
    every page; a link ended since, of another kind, into another namespace or mirror,
    from a document not asked or of another org is not."""
    notes, recap = "wiki://acme/notes", "wiki://acme/recap"
    ch = KeptCH(
        tmp_path,
        ddl("document_links"),
        _link(ORG, notes, 1, (MIRROR, "drive://acme/a")),
        _link(ORG, notes, 2, (MIRROR, "drive://acme/b")),
        _link(ORG, notes, 3, (MIRROR, "drive://acme/ended")),
        _link(ORG, notes, 3, (MIRROR, "drive://acme/ended"), version=2, tombstoned=True),
        _link(ORG, notes, 4, (MIRROR, "drive://acme/replaced"), kind="replaces"),
        _link(ORG, notes, 5, ("eng", "zoom://acme/planning")),
        _link(ORG, notes, 6, (OTHER_MIRROR, "drive://acme/c")),
        _link(ORG, recap, 7, (MIRROR, "drive://acme/a")),
        _link(ORG, "wiki://acme/other", 8, (MIRROR, "drive://acme/d")),
        _link("globex", notes, 9, (MIRROR, "drive://acme/e")),
    )
    found = await derived_rows.links_into(
        ORG,
        [("wiki", notes), ("wiki", recap)],
        [MIRROR],
        limit=2,
        ch=ch,  # type: ignore[arg-type]
    )
    assert [(d.source_uri, d.item_namespace, d.item_uri) for d in found] == [
        (notes, MIRROR, "drive://acme/a"),
        (notes, MIRROR, "drive://acme/b"),
        (recap, MIRROR, "drive://acme/a"),
    ]
    assert await derived_rows.links_into(ORG, [("wiki", notes)], [], ch=ch) == []  # type: ignore[arg-type]


X, Y = ("meetings", "meeting://acme/x"), ("meetings", "meeting://acme/y")
PARTS = 2


def _edges_part(part: int, edges: int) -> str:
    """Part `part` of the reverse table's rows, those whose number is `part` modulo
    `PARTS`: a live `derived_from` edge naming X and one naming Y from each of `edges`
    documents, 1,000 edges of another kind naming each, and 100 naming each of the 20
    items whose keys follow each one's."""
    columns = "org, target_namespace, target_key, kind, namespace, source_uri, edge_id, version"
    named = "concat('wiki://acme/p', leftPad(toString(number), 5, '0'))"
    arms = []
    for item in (X, Y):
        tk = target_key(ORG, *item)
        for n, kind, key, uri in (
            (edges, "derived_from", f"{tk}", named),
            (1_000, "rests_on", f"{tk}", "concat('wiki://acme/r', toString(number))"),
            (2_000, "derived_from", f"{tk} + 1 + intDiv(number, 100)", "toString(number)"),
        ):
            arms.append(
                f"SELECT '{ORG}', '{item[0]}', {key}, '{kind}', 'wiki', {uri},"
                f" generateUUIDv4(number), 1 FROM numbers({n}) WHERE number % {PARTS} = {part}"
            )
    return f"INSERT INTO loom.document_link_targets ({columns}) " + " UNION ALL ".join(arms)


def _kept_apart(tmp_path: Path, table: str, *inserts: str) -> KeptCH:
    """`table` on clickhouse-local holding `inserts`, one part each: merges are off, and
    a test that its bound counts parts fails here rather than pass on more of them."""
    ch = KeptCH(
        tmp_path,
        ddl(table),
        f"ALTER TABLE loom.{table} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1",
        *inserts,
    )
    [parts] = run(
        [],
        "SELECT count() AS n FROM system.parts"
        f" WHERE database = 'loom' AND table = '{table}' AND active",
        path=ch.path,
    )
    assert int(parts["n"]) == len(inserts)
    return ch


class _Measured:
    """A client over `path` that keeps, of each read, the rows it took and the rows
    ClickHouse read to answer it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.reads: list[tuple[list[dict[str, Any]], int]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows, read = rows_read(sql, params, path=self.path)
        self.reads.append((rows, read))
        return rows


@pytest.mark.parametrize("edges", [8_000, 7_000])
async def test_each_read_of_the_documents_built_from_items_reads_about_the_edges_it_takes(
    tmp_path: Path, edges: int
) -> None:
    """X and Y are each named by `edges` documents, in two parts, beside edges of another
    kind naming them and edges naming the items whose keys follow theirs: their reads take
    2,000 edges each, and with 7,000 one read takes X's last edges and Y's first. Fails
    when a read reads every edge of the items before its cursor (a tuple comparison the
    primary index does not prune) or past its limit (a FINAL read in key order that merges
    into blocks of about 65,000 rows): each reads them all, so the reads together read
    about the square of the edges over 2,000. Each read reads at most the edges it takes
    and four granules of each part around each item's edges it takes."""
    ch = _kept_apart(
        tmp_path, "document_link_targets", *(_edges_part(p, edges) for p in range(PARTS))
    )
    measured = _Measured(ch.path)

    found = await derived_rows.documents_from(ORG, [X, Y], limit=2_000, ch=measured)  # type: ignore[arg-type]

    assert [(d.source_uri, d.item_uri) for d in found] == [
        (f"wiki://acme/p{i:05}", item[1]) for i in range(edges) for item in (X, Y)
    ]
    reads = [
        (len(rows), len({r["target_key"] for r in rows}), read) for rows, read in measured.reads
    ]
    straddling = [1, 1, 1, 2, 1, 1, 1, 0] if edges == 7_000 else [1] * 8 + [0]
    assert [(taken, items) for taken, items, _ in reads] == [
        (2_000 if items else 0, items) for items in straddling
    ]
    over = [r for r in reads if r[2] > r[0] + 4 * 1024 * PARTS * max(r[1], 1)]
    assert over == [], reads


_ITEM = "meeting://acme/planning"
# the edges of the org, one in EVERY into the item: an odd EVERY puts some in each part
EDGE_ROWS, EVERY = 400_000, 25


def _operator_edges_part(part: int) -> str:
    """Part `part` of the org's memory edges, those whose number is `part` modulo
    `PARTS`, from the memory keys `notes/0000000` on: one in `EVERY` into the item, the
    rest into 1,000 other addresses."""
    return (
        "INSERT INTO loom.operator_edges (org, namespace, from_key, to_key, relation,"
        f" created_at) SELECT '{ORG}', 'wiki', concat('notes/', leftPad(toString(number), 7,"
        f" '0')), if(number % {EVERY} = 0, '{_ITEM}', concat('meeting://acme/other/',"
        " toString(number % 1000))), 'derived_from', toDateTime(86400)"
        f" FROM numbers({EDGE_ROWS}) WHERE number % {PARTS} = {part}"
    )


async def test_each_read_of_the_memory_edges_into_an_item_reads_on_only_to_its_limit(
    tmp_path: Path,
) -> None:
    """The item is named by 16,000 memory edges spread among 384,000 others of the org,
    in two parts, so the `to_key` index keeps every granule: its reads take 4,000 edges
    each, five reads in all. The first, whose cursor bounds nothing, reads every granule
    the index keeps on its threads. Fails when a later read reads every edge before its
    cursor (a tuple comparison the primary index does not prune) or every granule past its
    limit (a read on its threads): each reads the org's edges past its cursor, or all of
    them, so the reads together read about the org's edges once per read. Each later read
    reads at most the org's edges from its cursor to the last it takes and four granules
    of each part."""
    ch = _kept_apart(tmp_path, "operator_edges", *(_operator_edges_part(p) for p in range(PARTS)))
    measured = _Measured(ch.path)

    found = await derived_rows.memory_edges(ORG, [_ITEM], limit=4_000, ch=measured)  # type: ignore[arg-type]

    assert [e.memory_key for e in found] == [f"notes/{n:07}" for n in range(0, EDGE_ROWS, EVERY)]
    assert [len(rows) for rows, _ in measured.reads] == [4_000] * 4 + [0]
    spans, start = [], ""
    for rows, read in measured.reads:
        end = " AND from_key <= {end:String}" if rows else ""
        [span] = run(
            [],
            "SELECT count() AS n FROM loom.operator_edges WHERE from_key > {start:String}" + end,
            {"start": start, "end": rows[-1]["from_key"] if rows else ""},
            path=ch.path,
        )
        spans.append((int(span["n"]), read))
        start = rows[-1]["from_key"] if rows else start
    over = [(span, read) for span, read in spans[1:] if read > span + 4 * 8192 * PARTS]
    assert over == [], spans
