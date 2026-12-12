"""The Postgres-mode statement rules of tests/mode_shapes.py: what a request's statements
flag, and when an op's flagged targets break the entries."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.ch_statement_text import statement_shape
from tests import mode_shapes
from tests.integration.test_write_statement_shapes import READS, WRITES
from tests.mode_shapes import Allowed, Kept

KEEPERMAP = {"loom._migration_lock", "loom.graph_projections", "loom.task_leases"}
REFRESH = frozenset({statement_shape("SELECT count() FROM loom.blacklist_version FINAL")})


def _row(query: str, kind: str = "Select", seq: bool = False, **extra: Any) -> dict[str, Any]:
    tables = extra.pop("tables", [])
    return {
        "query": query,
        "query_kind": kind,
        "tables": tables,
        "settings": {"select_sequential_consistency": "1"} if seq else {},
        "log_comment": extra.pop("log_comment", "memory.set 1f2e"),
    }


def test_each_kind_of_statement_is_flagged_by_its_target() -> None:
    # Fails when a KeeperMap statement, a lease name, a FINAL read or a table of a
    # sequential read goes unflagged, or a statement the rules pass (an insert, a refresh
    # read) is flagged.
    site = "seq@knowledge.app.writes.handle_knowledge_delete"
    rows = [
        _row(
            "INSERT INTO loom.graph_projections FORMAT Native",
            "Insert",
            tables=["loom.graph_projections"],
        ),
        _row(
            "SELECT name FROM loom._migration_lock WHERE name IN ['memory_key/ab/3']",
            seq=True,
            tables=["loom._migration_lock"],
            log_comment=f"memory.pin 1f2e {site}",
        ),
        _row(
            "SELECT 1 FROM loom.namespaces AS n FINAL WHERE org = 'o'", tables=["loom.namespaces"]
        ),
        _row(
            "SELECT 1 FROM loom.documents FINAL JOIN loom.chunks USING (doc_id)",
            seq=True,
            tables=["loom.documents", "loom.chunks", "system.one"],
            log_comment=f"knowledge.delete 1f2e {site}",
        ),
        _row("SELECT count() FROM loom.blacklist_version FINAL", seq=True),
        _row(
            "INSERT INTO loom.memory SELECT * FROM loom.memory FINAL",
            "Insert",
            tables=["loom.memory"],
        ),
    ]
    assert mode_shapes.flagged(rows, KEEPERMAP, REFRESH) == {
        "keeper:graph_projections",
        "keeper:memory_key/",
        "final:namespaces",
        "seq:documents@knowledge.app.writes.handle_knowledge_delete",
        "seq:chunks@knowledge.app.writes.handle_knowledge_delete",
    }


def test_a_lease_insert_is_flagged_by_the_names_its_request_reads() -> None:
    # Fails when an insert that sends its lease names as data adds a target of its own
    # beside the named one, or goes unflagged when no statement names its lease.
    insert = _row(
        "INSERT INTO loom._migration_lock (name) VALUES", "Insert", tables=[mode_shapes.LEASES]
    )
    named = _row(
        "ALTER TABLE loom._migration_lock (DELETE WHERE name = 'knowledge-source:o:n:doc')",
        "Alter",
        tables=[mode_shapes.LEASES],
    )
    assert mode_shapes.flagged([insert, named], KEEPERMAP, REFRESH) == {"keeper:knowledge-source:"}
    assert mode_shapes.flagged([insert], KEEPERMAP, REFRESH) == {"keeper:_migration_lock"}


def test_a_sequential_read_without_its_site_is_named_for_the_setting() -> None:
    # Fails when a server that does not name sites passes the rules unnoticed.
    sent = mode_shapes.flagged(
        [_row("SELECT 1 FROM loom.memory", seq=True, tables=["loom.memory"])], KEEPERMAP, REFRESH
    )
    assert sent == {"seq:memory@?"}
    assert any("LOOM_CH_LOG_COMMENT_SEQ_SITE" in p for p in mode_shapes.problems("x", sent, -1))


ALLOWED = (Allowed(("memory.set",), "keeper:graph_projections", "graph marks", "N+1"),)
KEPT = (Kept(("memory.set",), "final:memory_embeddings", "scan"),)
SENT = {"keeper:graph_projections", "final:memory_embeddings"}


def test_targets_every_entry_names_pass() -> None:
    assert mode_shapes.problems("memory.set", SENT, -1, ALLOWED, KEPT) == []


def test_an_unlisted_keepermap_insert_fails() -> None:
    sent = SENT | {"keeper:task_leases"}
    assert mode_shapes.problems("memory.set", sent, -1, ALLOWED, KEPT) == [
        "unlisted: memory.set sends keeper:task_leases"
    ]


def test_an_entry_for_a_target_the_op_no_longer_sends_is_stale() -> None:
    sent = {"final:memory_embeddings"}
    assert mode_shapes.problems("memory.set", sent, -1, ALLOWED, KEPT) == [
        "stale: memory.set sent keeper:graph_projections in no request; delete its entry"
    ]


def test_an_entry_dated_n_expires_against_a_build_at_n_plus_one() -> None:
    dated_n = (Allowed(("memory.set",), "keeper:graph_projections", "a branch", "N"),)
    assert mode_shapes.problems("memory.set", SENT, -1, dated_n, KEPT) == []
    assert mode_shapes.problems("memory.set", SENT, 1, dated_n, KEPT) == [
        "expired: memory.set still sends keeper:graph_projections, due off the path in N (a branch)"
    ]


@pytest.mark.parametrize(("release", "offset"), [("N", 0), ("N+1", 1), ("N+3", 3)])
def test_a_release_is_an_offset_from_n(release: str, offset: int) -> None:
    assert mode_shapes.release_offset(release) == offset


def test_a_release_not_counted_from_n_is_refused() -> None:
    with pytest.raises(ValueError, match="N or N"):
        mode_shapes.release_offset("W+1")


def test_a_build_reaches_n_past_the_last_release_before_it(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mode_shapes.build_offset("1.4.1") == -1
    assert mode_shapes.build_offset("1.4.2") == -1
    assert mode_shapes.build_offset("1.5.0") == 0
    monkeypatch.setattr(mode_shapes, "AFTER_N", ((1, 6, 0),))
    assert mode_shapes.build_offset("1.5.3") == 0
    assert mode_shapes.build_offset("1.6.0") == 1


def test_main_has_reached_no_entry() -> None:
    # Fails when an entry has expired against the version this tree builds.
    from server import __version__

    build = mode_shapes.build_offset(__version__)
    assert [
        e for e in mode_shapes.P_ALLOWED if mode_shapes.release_offset(e.release) <= build
    ] == []


def test_every_entry_names_ops_the_shape_test_sends_and_a_release() -> None:
    # Fails on an entry nothing checks: its op is no case of the statement-shape test, so
    # the stale rule never reads it.
    cases = set(WRITES) | set(READS)
    for e in (*mode_shapes.P_ALLOWED, *mode_shapes.P_KEPT):
        assert set(e.ops) <= cases, e
    for e in mode_shapes.P_ALLOWED:
        mode_shapes.release_offset(e.release)
