"""A verbatim chunk row stores the class of the request that wrote it
(`loom.memory_chunks.source_class`), and memory.ask's probation reads a chunk by that
class before any other read: `external` holds it, another class Loom knows leaves it to
its parent's read, and a row that stores none is read by the turns its links name."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.memory.app import chunk_projection, labels, projection_failures
from server.memory.app.chunk_links import chunk_link_id
from server.memory.domain import probation
from server.memory.store import lookups
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    KeptCH,
    RecordedCH,
    ddl,
    ddl_less_vector_codec,
)

_NOW = datetime(2026, 1, 1, 9, 0, 0)
_TURNS = [
    {"role": "user", "content": "The harbor pilot boards at the outer buoy."},
    {"role": "assistant", "content": "Noted: the pilot boards at the outer buoy."},
]


class _CH:
    """Records inserts by table; an insert into one of `failing` raises. A read of the
    evidence rows answers `turns` and is recorded; every other read answers nothing."""

    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []
        self.failing: tuple[str, ...] = ()
        self.inserts: dict[str, list[dict[str, Any]]] = {}
        self.turn_reads: list[str] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        if table in self.failing:
            raise RuntimeError(f"insert into {table} unavailable")
        self.inserts.setdefault(table, []).extend(dict(r) for r in rows)

    async def query_all(self, sql: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory_evidence" not in sql:
            return []
        self.turn_reads.append(sql)
        return self.turns


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> _CH:
    """The chunk writer over a recording client, with one fixed vector per chunk, a fixed
    write time and every label set current (`labels.set_erased_since`)."""

    async def embedded(text: str, ranges: Any, chunks: list[str], embed: Any) -> list[Any]:
        return [SimpleNamespace(written=True, vector=[1.0, 0.0]) for _ in chunks]

    async def current(org: str, shadow: str, columns: Any) -> bool:
        return False

    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: SimpleNamespace(model_name="m"))
    monkeypatch.setattr(chunk_projection, "embed_chunks_of", embedded)
    monkeypatch.setattr(chunk_projection, "naive_utc_now", lambda: _NOW)
    monkeypatch.setattr(labels, "set_erased_since", current)
    return ch


def _request(**over: Any) -> SimpleNamespace:
    base = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "session_id": "s"}
    return SimpleNamespace(**{**base, "source_class": None, **over})


# --- the rule ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "long_value", "parent_found", "held"),
    [
        # A chunk of a conversation that stores `external` is held, with a live parent too.
        ("external", False, False, True),
        ("external", False, True, True),
        # Another class Loom knows: the parent's read alone.
        ("extracted", False, False, False),
        ("extracted", False, True, False),
        ("imported", False, False, False),
        ("derived", False, True, False),
        ("observed", False, True, False),
        ("asserted", False, True, False),
        # No class, or one this build does not know: the turns are read as well.
        ("", False, False, None),
        ("", False, True, None),
        ("a_later_class", False, True, None),
        # A chunk of a long value is its memory row's text: held by its own row only
        # when no live row of its parent was found.
        ("external", True, True, False),
        ("external", True, False, True),
        ("", True, True, False),
        ("", True, False, False),
        ("extracted", True, False, False),
    ],
)
def test_a_chunk_is_read_by_the_class_its_row_stores(
    stored: str, long_value: bool, parent_found: bool, held: bool | None
) -> None:
    assert (
        probation.chunk_held_by_row(stored, long_value=long_value, parent_found=parent_found)
        is held
    )


@pytest.mark.parametrize(
    ("turns", "stored"),
    [
        (["extracted", "extracted"], "extracted"),
        (["extracted", "external"], "external"),
        # `strictest_of` names `imported` over `external`, which would lose the hold.
        (["imported", "external"], "external"),
        (["", "external"], "external"),
        (["extracted", "imported"], "imported"),
        (["derived", "extracted"], "derived"),
        # A turn that stores no class is copied text.
        (["", "extracted"], "imported"),
    ],
)
def test_chunks_cut_from_several_turns_store_external_when_one_turn_does(
    turns: list[str], stored: str
) -> None:
    assert probation.class_of_turns(*turns) == stored


# --- the writers ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declared", "stored"),
    [
        (None, "extracted"),
        ("external", "external"),
        ("imported", "imported"),
        ("derived", "derived"),
    ],
)
async def test_a_request_s_chunks_store_the_class_its_turns_evidence_rows_take(
    writer: _CH, declared: str | None, stored: str
) -> None:
    """The chunk rows of a request store the class its evidence rows store: the class it
    declared, else `extracted`, by the one rule both writes share
    (`provenance.source_class_for`). Fails when a chunk row stores no class."""
    from server.memory.domain.provenance import source_class_for

    request = _request(source_class=declared)
    await chunk_projection.write_memory_chunks(request, _TURNS, evidence_ids=["e1", "e2"])
    rows = writer.inserts["loom.memory_chunks"]
    assert rows and {r["source_class"] for r in rows} == {stored}
    assert stored == source_class_for(default="extracted", requested=declared)


async def test_a_request_s_class_is_read_from_its_own_field(writer: _CH) -> None:
    """Every input the writer takes carries `source_class`, None when it declares none.
    One without the field is no request's input: the write fails and stores no chunk.
    Fails when such an input is stored under a class nothing declared."""
    request = _request()
    del request.source_class
    with pytest.raises(AttributeError):
        await chunk_projection.write_memory_chunks(request, _TURNS)
    assert "loom.memory_chunks" not in writer.inserts


async def test_a_class_read_from_the_turns_wins_over_the_request_s(writer: _CH) -> None:
    """The retry of a failed chunk write has no request: it hands the writer the class it
    read from the turns it cuts."""
    await chunk_projection.write_memory_chunks(_request(), _TURNS, source_class="external")
    assert {r["source_class"] for r in writer.inserts["loom.memory_chunks"]} == {"external"}


async def test_chunks_stored_under_a_label_store_the_request_s_class(writer: _CH) -> None:
    """The chunks a capture stores in a derived shadow carry its label and store the class
    the request declared, as the chunks of the namespace itself do: the hold reads the
    row of either. Fails when the labelled write stores no class."""
    label = {"label_set_id": 7, "reach_removed": []}
    await chunk_projection.write_memory_chunks(
        _request(source_class="external"), _TURNS, evidence_ids=["e1", "e2"], label=label
    )
    rows = writer.inserts["loom.memory_chunks"]
    assert rows and {r["source_class"] for r in rows} == {"external"}
    assert all(r["label_set_id"] == 7 and r["reach_removed"] == [] for r in rows)


def _turn_rows(*classes: str) -> list[dict[str, Any]]:
    return [
        {
            "role": "user",
            "content": f"turn {n} about the harbor",
            "user_id": "u",
            "evidence_id": f"00000000-0000-0000-0000-{n:012x}",
            "source_class": stored,
        }
        for n, stored in enumerate(classes, start=1)
    ]


def _failure(projection: str, **over: Any) -> SimpleNamespace:
    base = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "projection": projection,
        "memory_keys": ["k"],
        "source_resource_id": "memory.set_from_messages:s:-",
        "payload": {},
    }
    return SimpleNamespace(**{**base, **over})


@pytest.mark.parametrize(
    ("turns", "stored"),
    [
        (["extracted", "extracted"], "extracted"),
        (["extracted", "external"], "external"),
        (["imported", "external"], "external"),
        (["extracted", "imported"], "imported"),
    ],
)
async def test_a_retried_chunk_write_stores_the_class_of_the_turns_it_cuts(
    writer: _CH, turns: list[str], stored: str
) -> None:
    """The retry of a failed chunk write cuts every live turn of the source again, from
    their evidence rows, and reads each turn's class in the same statement. Its chunks
    store `external` when one of those turns does, else the strictest of them, so a
    source whose requests declared different classes is held whole. Fails when the
    retry's chunks store no class, or name `imported` for a mix that holds `external`."""
    writer.turns = _turn_rows(*turns)
    await projection_failures._retry_memory_chunks(_failure("memory_chunks"), ch=writer)
    (read,) = writer.turn_reads
    assert "source_class" in read.split("FROM loom.memory_evidence")[0]
    rows = writer.inserts["loom.memory_chunks"]
    assert rows and {r["source_class"] for r in rows} == {stored}
    # The links name each turn the chunks were cut from.
    linked = {r["evidence_id"] for r in writer.inserts["loom.memory_chunk_sources"]}
    assert linked == {t["evidence_id"] for t in writer.turns}


async def test_a_retry_of_chunks_stored_under_a_label_stores_the_class_of_its_turns(
    writer: _CH,
) -> None:
    """The retry of a failed write of chunks stored in a derived shadow cuts the failed
    call's turns again and stores their class with the label the failure names. Fails
    when those chunks store no class, or the class without the label."""
    writer.turns = _turn_rows("external", "extracted")
    failure = _failure(
        projection_failures.CHUNKS_APART,
        payload={
            "label_set_id": 7,
            "reach_removed": [],
            "user_id": "u",
            "evidence_ids": [t["evidence_id"] for t in writer.turns],
        },
    )
    await projection_failures._retry_memory_chunks(failure, ch=writer)
    rows = writer.inserts["loom.memory_chunks"]
    assert rows and {(r["source_class"], r["label_set_id"]) for r in rows} == {("external", 7)}


async def test_a_failed_link_insert_records_the_request_s_chunks_and_turns(
    monkeypatch: pytest.MonkeyPatch, writer: _CH
) -> None:
    """When the link insert of a chunk write fails, the failure names the request's own
    chunks and the lines each of its turns holds in them, so the retry links those chunks
    to those turns and to no other request's."""
    recorded: list[dict[str, Any]] = []

    async def record(_input: Any, **kw: Any) -> None:
        recorded.append(kw)

    monkeypatch.setattr(chunk_projection, "record_input_projection_failure", record)
    writer.failing = ("loom.memory_chunk_sources",)
    await chunk_projection.write_memory_chunks(_request(), _TURNS, evidence_ids=["e1", "e2"])
    (chunk,) = writer.inserts["loom.memory_chunks"]
    (failure,) = recorded
    assert failure["projection"] == "memory_chunk_sources"
    assert failure["payload"] == {
        "session_id": "s",
        "chunk_count": 1,
        "chunks": [[0, chunk["content_sha256"], 1, 2]],
        "evidence_refs": [[1, 1, "e1"], [2, 2, "e2"]],
    }


# --- the link retry, on the tables ---------------------------------------------------


def _evidence(n: int, stored: str, *, retired: bool = False) -> dict[str, Any]:
    return {
        "evidence_id": f"00000000-0000-0000-0000-{n:012x}",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "session_id": "s",
        "role": "user",
        "content": f"turn {n}",
        "content_sha256": "",
        "observed_at": f"2026-01-01 08:0{n}:00",
        "created_at": "2026-01-01 00:00:01",
        "source_class": stored,
        "source_resource_id": "memory.set_from_messages:s:-",
        "tombstoned_at": "2026-01-02 00:00:00" if retired else None,
    }


def _chunk(sha: str, stored: str = "") -> dict[str, Any]:
    """Chunk 0 of session `s`, lines 1 to 2, whose text hashes to `sha` repeated: each
    request of a session numbers its chunks and their lines from its own first turn."""
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "session_id": "s",
        "chunk_index": 0,
        "content_sha256": sha * 64,
        "content": f"harbor text {sha}",
        "embedding": [0.1, 0.2],
        "embedding_model": "m",
        "embedding_dim": 2,
        "line_start": 1,
        "line_end": 2,
        "source_class": stored,
        "created_at": "2026-01-01 00:00:01",
    }


async def _two_requests(path: Path) -> KeptCH:
    """One session of two requests: the first wrote chunk `a` from turns 1 and 2 of
    Loom's own class, the second chunk `b` from turns 3 and 4, declared `external`."""
    kept = KeptCH(
        path,
        ddl_less_vector_codec("memory_chunks"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
    )
    await kept.insert(
        "loom.memory_evidence",
        [_evidence(1, "extracted"), _evidence(2, "extracted")]
        + [_evidence(3, "external"), _evidence(4, "external", retired=True)],
    )
    await kept.insert("loom.memory_chunks", [_chunk("a", "extracted"), _chunk("b", "external")])
    return kept


async def _links(kept: KeptCH) -> list[tuple[str, str, str | None]]:
    rows = await kept.query_all(
        "SELECT substring(toString(content_sha256), 1, 1) AS sha, memory_key, "
        "if(isNull(evidence_id), NULL, toString(evidence_id)) AS turn "
        "FROM loom.memory_chunk_sources FINAL ORDER BY sha, memory_key, turn"
    )
    return [(r["sha"], r["memory_key"], r["turn"]) for r in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_link_retry_links_the_failed_request_s_chunks_to_its_own_turns(
    tmp_path: Path,
) -> None:
    """The statements run on the tables. A session of two requests holds two chunks at
    index 0, each cut from its own request's turns at lines 1 to 2. The retry of the
    second request's failed link insert links that request's chunk to that request's
    live turns, as the failure names them, and writes no link of the first request's
    chunk. A turn retired since the failure is left out. Fails when the retry numbers
    lines over every turn of the source, which names the first request's turns for
    both chunks, or reads the turns under the chunk rows' source name, which no
    evidence row stores, and names no turn."""
    kept = await _two_requests(tmp_path)
    failure = _failure(
        "memory_chunk_sources",
        payload={
            "session_id": "s",
            "chunk_count": 1,
            "chunks": [[0, "b" * 64, 1, 2]],
            "evidence_refs": [
                [1, 1, "00000000-0000-0000-0000-000000000003"],
                [2, 2, "00000000-0000-0000-0000-000000000004"],
            ],
        },
    )
    await projection_failures._retry_memory_chunk_sources(failure, ch=kept)
    assert await _links(kept) == [("b", "k", "00000000-0000-0000-0000-000000000003")]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_link_retry_of_a_failure_that_names_no_chunk_links_no_turn(
    tmp_path: Path,
) -> None:
    """A failure that names neither its chunks nor its turns, as a build that records
    neither writes it, cannot tell the session's requests apart: the retry links every
    live chunk of the session to the failure's memory keys and to no turn, so no link
    names a turn of another request. The link table keys a link by session and index,
    so the links of the two chunks at index 0 are one row there."""
    kept = await _two_requests(tmp_path)
    failure = _failure(
        "memory_chunk_sources",
        payload={
            "session_id": "s",
            "chunk_count": 1,
            "source_resource_id": "memory.set_from_messages:s",
        },
    )
    await projection_failures._retry_memory_chunk_sources(failure, ch=kept)
    assert [(key, turn) for _sha, key, turn in await _links(kept)] == [("k", None)]


# --- the hold ------------------------------------------------------------------------


def _hold_tables() -> RecordedCH:
    """The link and evidence tables, empty: no link and no evidence row of any chunk."""
    return RecordedCH(ddl("memory_chunk_sources"), ddl("memory_evidence"))


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_parentless_chunk_that_stores_external_is_held_with_no_link_read() -> None:
    """A chunk whose row stores `external` is held while memory.ask's pool holds
    `external` rows out, though no link names a turn it copies and no evidence row of
    its request exists: the hold is read from the row, so it needs neither the links,
    which are written after the chunk, nor the request's turns. Nothing is read. Fails
    when the hold waits for a link to name an `external` turn."""
    from server.memory.app.ask.identifiers import _injected_hits

    ch = _hold_tables()
    chunks = [
        {"memory_key": "chunk:s:0", "parent_memory_key": "", "source_class": "external"},
        {"memory_key": "chunk:s:1", "parent_memory_key": "", "source_class": "extracted"},
    ]
    with probation.holding_out(True):
        rows = await memory_repo.with_parent_classes(
            chunks,
            org="o",
            namespace="n",
            ch=ch,
            session_id=None,
            session_ids=[],
            run_id=None,
            agent="*",
            user_id=None,
        )
    assert [r["parent_unattested_external"] for r in rows] == [True, False]
    assert ch.answers == []
    hits = _injected_hits([{**r, "content_excerpt": "t"} for r in rows], [])
    kept, held = probation.exclude_unverified_external(hits)
    assert [h.memory_key for h in kept] == ["chunk:s:1"] and held == 1


def _link(index: int, turn: int) -> str:
    return (
        "INSERT INTO loom.memory_chunk_sources (org, namespace, session_id, chunk_index,"
        " content_sha256, memory_key, evidence_id) VALUES ('o', 'n', 's', "
        f"{index}, repeat('b', 64), '', '00000000-0000-0000-0000-{turn:012x}')"
    )


def _stored_turn(turn: int, stored: str) -> str:
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, user_id,"
        " session_id, role, content, content_sha256, source_class) VALUES"
        f" ('00000000-0000-0000-0000-{turn:012x}', 'o', 'n', 'a', 'u', 's', 'user', 'said',"
        f" '', '{stored}')"
    )


# The agent and user of a chunk's row, which the read of its turns names: those the
# evidence rows of `_stored_turn` are stored under.
_WRITER = {"agent": "a", "user_id": "u"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_chunk_that_stores_extracted_is_kept_though_a_link_names_an_external_turn() -> None:
    """A link names its chunk by session and index alone, and every request of a session
    numbers its chunks from 0, so a link at `chunk:s:0` that names an `external` turn can
    be another request's. A chunk whose row stores `extracted` is of a request whose
    turns are Loom's own extraction: its row is the record of that request, where the
    link is shared by every chunk at its session and index, so it is kept and its links
    are not read. The chunk at the same key whose row stores no class is held by that
    link. Fails when a stored class is overridden by a link of the same key."""
    ch = RecordedCH(
        ddl("memory_chunk_sources"),
        ddl("memory_evidence"),
        _stored_turn(1, "external"),
        _link(0, 1),
    )
    chunks = [
        {"memory_key": "chunk:s:0", "parent_memory_key": "", "source_class": "extracted"},
        {"memory_key": "chunk:s:0", "parent_memory_key": "", "source_class": "", **_WRITER},
    ]
    with probation.holding_out(True):
        rows = await memory_repo.with_parent_classes(
            chunks,
            org="o",
            namespace="n",
            ch=ch,
            session_id=None,
            session_ids=[],
            run_id=None,
            agent="*",
            user_id=None,
        )
    assert [r["parent_unattested_external"] for r in rows] == [False, True]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("turn", "parent_held", "held"),
    [("external", False, True), ("extracted", False, False), ("extracted", True, True)],
    ids=["external_turn", "own_turn", "held_by_its_parent"],
)
async def test_a_chunk_that_stores_no_class_is_read_by_its_turns_beside_its_parent(
    turn: str, parent_held: bool, held: bool
) -> None:
    """A chunk whose row stores no class and whose parent key has a live row is held when
    that row is an `external` row nobody attested or when a turn it copies stores
    `external`: either holds it. The turns are read only for a chunk its parent's read
    did not hold. Fails when a live parent of Loom's own text keeps a chunk that copies
    an `external` turn."""
    ch = RecordedCH(
        ddl("memory_chunk_sources"), ddl("memory_evidence"), _stored_turn(1, turn), _link(0, 1)
    )
    rows = [
        {
            "memory_key": "chunk:s:0",
            "parent_memory_key": "k",
            "source_class": "",
            "parent_classes": ["external" if parent_held else "extracted"],
            "parent_unattested_external": parent_held,
            **_WRITER,
        }
    ]
    with probation.holding_out(True):
        judged = await lookups.held_by_copied_turns(rows, org="o", namespace="n", ch=ch)
    assert [bool(r["parent_unattested_external"]) for r in judged] == [held]
    assert len(ch.answers) == (0 if parent_held else 1)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("turn", ["external", "extracted"])
async def test_an_imported_chunk_s_link_at_the_position_changes_no_read_of_turns(turn: str) -> None:
    """An imported chunk with no user, at the session and index of a chunk whose row stores
    no class, names itself in its link (`chunk_link_id`) and copies no turn. Reading the
    turns of the chunk the caller asks about runs the same statements and answers the
    same with that link as without it, so whether a chunk the caller may not read is
    stored there changes nothing it can observe. Fails when the import's link counts as
    a turn the read did not find, which runs the read of every turn id of the namespace."""
    sha = hashlib.sha256(b"an imported passage about the harbor").hexdigest()
    imported = (
        "INSERT INTO loom.memory_chunk_sources (org, namespace, session_id, chunk_index,"
        " content_sha256, memory_key, evidence_id)"
        f" VALUES ('o', 'n', 's', 0, '{sha}', 'k', '{chunk_link_id(sha)}')"
    )
    rows = [
        {
            "memory_key": "chunk:s:0",
            "parent_memory_key": "k",
            "source_class": "",
            "parent_classes": ["extracted"],
            "parent_unattested_external": False,
            **_WRITER,
        }
    ]
    seen = []
    for extra in ((), (imported,)):
        ch = RecordedCH(
            ddl("memory_chunk_sources"),
            ddl("memory_evidence"),
            _stored_turn(1, turn),
            _link(0, 1),
            *extra,
        )
        with probation.holding_out(True):
            judged = await lookups.held_by_copied_turns(
                [dict(r) for r in rows], org="o", namespace="n", ch=ch
            )
        seen.append(([bool(r["parent_unattested_external"]) for r in judged], ch.answers))
    assert seen[1] == seen[0]
    assert seen[0][0] == [turn == "external"] and len(seen[0][1]) == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("parent_found", "held"), [(True, False), (False, True)], ids=["live_row", "no_live_row"]
)
async def test_a_long_value_s_chunk_is_judged_by_its_memory_row(
    parent_found: bool, held: bool
) -> None:
    """A chunk of a long `memory.set` value is the text of its memory row, which an
    attestation of that row covers: one that stores `external` under a live, attested
    row is kept, as that row is, and held by its own row only when the read found no
    live row of its key. No link is read for it."""
    ch = _hold_tables()
    rows = [
        {
            "memory_key": "chunk:memory.set:notes:0",
            "parent_memory_key": "notes",
            "source_url": "memory.set:notes",
            "source_class": "external",
            "parent_classes": ["external"] if parent_found else [],
            "parent_unattested_external": False,
        }
    ]
    with probation.holding_out(True):
        judged = await lookups.held_by_copied_turns(rows, org="o", namespace="n", ch=ch)
    assert [bool(r["parent_unattested_external"]) for r in judged] == [held]
    assert ch.answers == []


async def test_a_capture_s_chunk_in_a_session_named_as_a_key_s_is_held_by_its_own_row(
    writer: _CH,
) -> None:
    """A capture may name its session as a long value's chunks name theirs
    (`memory.set:<key>`), and its first fact may take that key. Its chunks are still the
    text of its turns, which their source says: one that stores `external` is held though
    its parent key has a live `external` row an attestation covers, and nothing is read.
    Fails when the session's name alone makes a chunk a long value's, which an
    attestation of its parent's row releases."""
    request = _request(session_id="memory.set:notes", source_class="external")
    await chunk_projection.write_memory_chunks(request, _TURNS, parent_memory_keys=["notes"])
    (written,) = writer.inserts["loom.memory_chunks"]
    row = {
        "memory_key": f"chunk:{written['session_id']}:{written['chunk_index']}",
        **{name: written[name] for name in ("parent_memory_key", "source_url", "source_class")},
        "parent_classes": ["external"],
        "parent_unattested_external": False,
    }
    assert (row["memory_key"], row["parent_memory_key"]) == ("chunk:memory.set:notes:0", "notes")
    with probation.holding_out(True):
        (judged,) = await lookups.held_by_copied_turns([row], org="o", namespace="n", ch=writer)
    assert judged["parent_unattested_external"] is True
    assert writer.turn_reads == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("declared", "held"), [("external", True), (None, False)], ids=["external", "extracted"]
)
async def test_a_written_chunk_is_read_back_with_its_class_and_held_by_it(
    tmp_path: Path, writer: _CH, declared: str | None, held: bool
) -> None:
    """The row the writer builds, stored in the table and read back by the injection's
    chunk read: the class the request declared comes back on the row, and under the hold
    a chunk of an `external` request is held with no link and no evidence row stored."""
    await chunk_projection.write_memory_chunks(_request(source_class=declared), _TURNS)
    (written,) = writer.inserts["loom.memory_chunks"]
    kept = KeptCH(
        tmp_path,
        ddl_less_vector_codec("memory_chunks"),
        ddl("memory_chunk_sources"),
        ddl("memory_evidence"),
    )
    await kept.insert("loom.memory_chunks", [written])
    (read,) = await memory_repo.find_chunks_by_identifier(
        org="o",
        namespace="n",
        identifiers=["harbor pilot"],
        ch=kept,
        session_id=None,
        session_ids=[],
        run_id=None,
        agent="*",
        user_id=None,
    )
    assert read["memory_key"] == "chunk:s:0"
    assert (read["agent"], read["user_id"]) == ("a", "u")
    assert read["source_class"] == written["source_class"] == (declared or "extracted")
    assert read["content_excerpt"] == written["content"]
    with probation.holding_out(True):
        (judged,) = await memory_repo.with_parent_classes(
            [read],
            org="o",
            namespace="n",
            ch=kept,
            session_id=None,
            session_ids=[],
            run_id=None,
            agent="*",
            user_id=None,
        )
    assert judged["parent_unattested_external"] is held


# --- the cost of the hold in one ask -------------------------------------------------

_NAMED = "PR 117831 fixed the amd_tsan flaky timeout; see PR 117999 and commit abcdef1234"


def _turns(
    namespace: str, index: int = 0, *, held: int = 0, links: int = 1, found: int = 1
) -> dict[str, Any]:
    """What the keyed read of the turns answers for `chunk:s1:<index>` of `namespace`:
    whether a turn found under its row's writer is `external`, and how many of the turns
    its links name were found there."""
    return {
        "namespace": namespace,
        "session_id": "s1",
        "chunk_index": index,
        "held": held,
        "links": links,
        "found": found,
    }


class _AskWorld:
    """The reads of one ask over one chunk without a class, `chunk:s1:0`: the chunk
    leg's nearest candidate, with the window row `chunk:s1:1` beside it, and the chunk
    every read by identifier and by session date returns. Records the chunks each keyed
    read of the turns they copy names and answers it with `copied` (`_turns`), and those
    each read by id names, answered with `by_id`, the chunks a turn of which is
    `external`: no row of either unless a case names one."""

    def __init__(self) -> None:
        self.turn_reads: list[list[tuple[str, int]]] = []
        # The namespaces and the writers (agent, user, session) each of those reads names.
        self.turn_scopes: list[tuple[list[str], list[tuple[str, ...]]]] = []
        self.copied: list[dict[str, Any]] = []
        self.id_reads: list[list[tuple[str, int]]] = []
        self.by_id: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        from tests.unit.test_chunk_leg_pg_heads import _cand, _row

        own = {"parent_classes": ["asserted"], "parent_unattested_external": 0}
        if "loom.memory_chunk_sources" in sql:
            chunks = sorted(tuple(c) for c in params["chunks"])
            if "writers" not in params:
                self.id_reads.append(chunks)
                return self.by_id
            self.turn_reads.append(chunks)
            self.turn_scopes.append((list(params["nss"]), [tuple(w) for w in params["writers"]]))
            return self.copied
        if "is_neighbor" in sql:  # stage 2: the candidate and its window row
            named = {"content_excerpt": _NAMED, "content_full": _NAMED}
            return [
                _row("s1", 0, "live", 0.1, **own, **named),
                _row("s1", 1, "live", 0.15, is_neighbor=1, **own),
            ]
        if "FROM loom.memory_chunks AS c" in sql:  # stage 1
            return [_cand("s1", 0, "live", 0.1)]
        if "AS parent_classes" in sql:  # the parent read of the chunks an injection took
            return [{"memory_key": "live", **own}]
        return []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
        from server.memory.app import search as hsearch
        from tests.unit.test_chunk_leg_pg_heads import _leg

        async def chunk_search(search_input: Any) -> MemorySearchOutput:
            hits = []
            for h in await _leg(self, org="o", namespace="ns", top_k=5):
                hit = _MemorySearchHit(
                    memory_key=h.memory_key,
                    memory_type="episodic",
                    content_excerpt=h.content_excerpt,
                    distance=0.2,
                    similarity=0.8,
                    rank_score=0.8,
                    source="chunk",
                    parent_memory_key="live",
                )
                hit._repeats_unattested_external = h.repeats_unattested_external
                hits.append(hit)
            return MemorySearchOutput(results=hits, embedding_model="fake-embed")

        async def no_facts(**_: Any) -> list[dict[str, Any]]:
            return []

        async def the_chunk(**_: Any) -> list[dict[str, Any]]:
            return [
                {
                    "memory_key": "chunk:s1:0",
                    "namespace": "ns",
                    "parent_memory_key": "live",
                    "memory_type": "episodic",
                    "content_excerpt": _NAMED,
                    "source_url": "",
                    "source_class": "",
                    "agent": "bot",
                    "user_id": "u",
                }
            ]

        def no_embedder() -> Any:
            raise RuntimeError("no embedder")

        monkeypatch.setattr(hsearch, "handle_memory_search", chunk_search)
        monkeypatch.setattr(memory_repo, "find_by_identifier", no_facts)
        monkeypatch.setattr(memory_repo, "find_chunks_by_identifier", the_chunk)
        monkeypatch.setattr(memory_repo, "find_chunks_by_session_date", the_chunk)
        monkeypatch.setattr(memory_repo, "read_your_writes_enabled", lambda: False)
        monkeypatch.setattr(lookups, "_default_client", lambda: self)
        monkeypatch.setattr("server.embedding.get_embedder", no_embedder)


@pytest.mark.parametrize(
    "question",
    [
        "when did she meet Samantha",
        "Is the amd_tsan flaky timeout on PR 117831 a known gap?",
        "I mentioned PR 117831 a couple of days ago, what was the flaky timeout?",
    ],
    ids=["plain", "names_an_identifier", "names_an_identifier_and_a_time"],
)
async def test_one_ask_reads_the_turns_of_a_chunk_without_a_class_once(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    """One memory.ask meets the same chunk in several reads: its search's candidates,
    the rows its question names, a hop of their chase and the sessions its dates
    mention. Each of them judges the chunk, and the turns a chunk without a class copies
    are read once for the whole ask: here once for the candidate and once for its
    window row, whatever the question names. Fails when a later read of the same ask
    reads the same chunk's turns again, or when a read of the ask could not class its
    chunks: a failed one is noted and reads nothing."""
    from server.observability import degradations
    from tests.unit.memory_ask_world import ask_memory, make_env

    make_env(monkeypatch)
    world = _AskWorld()
    world.install(monkeypatch)
    noted: list[str] = []
    partial = degradations.partial

    def note(op: str, reason: str, err: BaseException | None = None) -> None:
        noted.append(reason)
        partial(op, reason, err)

    monkeypatch.setattr(degradations, "partial", note)
    await ask_memory(query=question, observation_date="2024-05-10")
    assert world.turn_reads == [[("s1", 0)], [("s1", 1)]]
    assert world.turn_scopes == [(["ns"], [("bot", "u", "s1")])] * 2
    assert not {"chunk_parents_unread", "chunk_leg_dropped", "chunk_windows_dropped"} & set(noted)


async def test_the_answers_of_one_ask_s_turn_reads_end_with_it() -> None:
    """The answers are kept for one fill of a pool: the next ask reads a chunk's turns
    again, so a link written since is read, and nothing is kept with the hold off."""
    ch = _AskWorld()
    row = {"memory_key": "chunk:s1:0", "source_class": "", "parent_classes": [], **_WRITER}
    for _ in range(2):
        with probation.holding_out(True):
            await lookups.held_by_copied_turns([dict(row)], org="o", namespace="ns", ch=ch)
            await lookups.held_by_copied_turns([dict(row)], org="o", namespace="ns", ch=ch)
    assert ch.turn_reads == [[("s1", 0)], [("s1", 0)]]
    with probation.holding_out(False):
        assert probation.copied_turn_holds() == {}
    assert probation.copied_turn_holds() == {}


async def test_a_chunk_one_read_of_an_ask_found_held_is_held_in_its_later_reads() -> None:
    """A chunk without a class that copies an `external` turn is held in every read of
    one ask that meets it: the first reads its turns, and a later one holds the chunk by
    the answer the first kept, with no second read. Fails when a kept answer no longer
    holds the chunk, so that only the first read of an ask holds it."""
    ch = _AskWorld()
    ch.copied = [_turns("ns", held=1)]
    row = {"memory_key": "chunk:s1:0", "source_class": "", "parent_classes": [], **_WRITER}
    with probation.holding_out(True):
        first = await lookups.held_by_copied_turns([dict(row)], org="o", namespace="ns", ch=ch)
        later = await lookups.held_by_copied_turns([dict(row)], org="o", namespace="ns", ch=ch)
    assert [r.get("parent_unattested_external") for r in first + later] == [True, True]
    assert ch.turn_reads == [[("s1", 0)]]


async def test_one_ask_keeps_a_chunk_s_answer_under_the_namespace_of_its_row() -> None:
    """Rows of two namespaces, and of two agents in one of them, can name one session and
    index. One read names every namespace and writer among them and each row takes the
    answer of its own namespace, whichever agent wrote it, as a link names its chunk by
    namespace, session and index: here the chunk of `shared` copies an `external` turn
    and the chunk of `ns` none. A later read of the ask holds the same rows by the
    answers kept, one per namespace, with no second read. Fails when an answer kept for
    one namespace is served to a row of another."""
    ch = _AskWorld()
    ch.copied = [_turns("shared", held=1), _turns("ns")]
    row = {"memory_key": "chunk:s1:0", "source_class": "", "parent_classes": [], **_WRITER}
    rows = [row, {**row, "agent": "b"}, {**row, "namespace": "shared"}]
    with probation.holding_out(True):
        first = await lookups.held_by_copied_turns(
            [dict(r) for r in rows], org="o", namespace="ns", ch=ch
        )
        later = await lookups.held_by_copied_turns(
            [dict(r) for r in rows], org="o", namespace="ns", ch=ch
        )
        assert probation.copied_turn_holds() == {("ns", "s1", 0): False, ("shared", "s1", 0): True}
    assert [bool(r.get("parent_unattested_external")) for r in first + later] == [
        False,
        False,
        True,
    ] * 2
    assert ch.turn_reads == [[("s1", 0)]]
    assert ch.id_reads == []
    assert ch.turn_scopes == [(["ns", "shared"], [("a", "u", "s1"), ("b", "u", "s1")])]


async def test_a_chunk_with_a_turn_not_found_under_its_row_s_writer_is_read_by_id() -> None:
    """The keyed read finds the turns stored under the writer of a chunk's row. A chunk it
    does not hold, with a link whose turn it did not find, is read once more by the ids
    of its turns: here `chunk:s1:0`, one of whose two turns was found, which that read
    holds. `chunk:s1:1`, whose turns were all found, and `chunk:s1:2`, which a turn that
    was found already holds, are not read again. A later read of the ask reads nothing.
    Fails when a chunk with a turn the keyed read did not find is served without the
    read by id, or when that read is sent for a chunk that needs none."""
    ch = _AskWorld()
    ch.copied = [
        _turns("ns", 0, links=2, found=1),
        _turns("ns", 1, links=2, found=2),
        _turns("ns", 2, held=1, links=2, found=1),
    ]
    ch.by_id = [{"namespace": "ns", "session_id": "s1", "chunk_index": 0}]
    rows = [
        {"memory_key": f"chunk:s1:{i}", "source_class": "", "parent_classes": [], **_WRITER}
        for i in range(3)
    ]
    with probation.holding_out(True):
        for _ in range(2):
            judged = await lookups.held_by_copied_turns(
                [dict(r) for r in rows], org="o", namespace="ns", ch=ch
            )
            assert [bool(r.get("parent_unattested_external")) for r in judged] == [
                True,
                False,
                True,
            ]
    assert ch.turn_reads == [[("s1", 0), ("s1", 1), ("s1", 2)]]
    assert ch.id_reads == [[("s1", 0)]]
