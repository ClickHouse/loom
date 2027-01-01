"""Precedent answers for memory.ask.

A synthesized answer is served again, without an LLM call, only when the
fresh synthesis window is byte-identical to the evidence it was written
from: same (namespace, key) set, same content_sha256 per key, and for a
superseded row the same row that replaced it and the same day it was
replaced. Everything else — an edited memory, a key that left or entered
the window, an unhashed row, an expired row — is a miss and the ask
synthesizes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.memory.api.models_ask import MemoryAskInput
from server.memory.domain import precedents as pure
from server.memory.domain.precedents import Evidence, Precedent
from server.memory.store import ask_precedents as repo
from server.memory.store import reads
from tests.unit import clickhouse_local

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

H1 = "a" * 64
H2 = "b" * 64
# What a superseded row holds of its state: the row that replaced it and the day.
_REPLACED_BY = "22222222-2222-4222-8222-222222222222"
_STATE = f"{_REPLACED_BY} 2026-01-05"
# Two ranked rows a window leaves out, as a precedent lists them: one stored in `b`.
_NAMED = frozenset({("b", "m4"), ("ns", "m3")})


def _ev(**pairs: str) -> Evidence:
    return Evidence({("ns", k): h for k, h in pairs.items()})


def _prec(answer: str = "Blue [m1].", evidence: Evidence | None = None, **kw: Any) -> Precedent:
    return Precedent(
        precedent_key="k" * 64,
        question="what is my favorite color",
        answer=answer,
        cited_keys=["m1"],
        evidence=evidence or _ev(m1=H1, m2=H2),
        **kw,
    )


# ---- pure part ------------------------------------------------------------


def test_key_ignores_case_whitespace_and_trailing_punctuation_but_not_shape() -> None:
    a = pure.precedent_key("What is my  favorite color?", "s1")
    assert a == pure.precedent_key("what is my favorite color", "s1")
    assert a != pure.precedent_key("what is my favorite color", "s2")
    assert a != pure.precedent_key("what is my favourite color", "s1")
    assert len(a) == 64


def test_window_identity_is_ordered_deduplicated_and_namespace_aware() -> None:
    w = [
        SimpleNamespace(memory_key="m1", namespace=""),
        SimpleNamespace(memory_key="m2", namespace="other"),
        SimpleNamespace(memory_key="m1", namespace=""),
        SimpleNamespace(memory_key="", namespace=""),
    ]
    assert pure.window_identity(w, "ns") == [("ns", "m1"), ("other", "m2")]


def test_window_identity_keys_a_labelled_row_by_the_shadow_it_is_stored_in() -> None:
    """A labelled row and the target's row of one key are two rows: a window that holds
    one is never the window that holds the other."""
    w = [
        SimpleNamespace(memory_key="r1", namespace="ns", _row_namespace="ns~derived"),
        SimpleNamespace(memory_key="r1", namespace="ns", _row_namespace="ns"),
        SimpleNamespace(memory_key="m1", namespace="", row_namespace="ns"),
        SimpleNamespace(memory_key="m2", namespace=""),
    ]
    assert pure.window_identity(w, "ns") == [
        ("ns~derived", "r1"),
        ("ns", "r1"),
        ("ns", "m1"),
        ("ns", "m2"),
    ]


def test_a_window_holds_no_row_the_keys_scopes_leave_out() -> None:
    """A row is in the key's scopes only when its target is one of them, and a row stored in
    a shadow, or one whose leg read a label set on it, only when its target's scope reads
    that shadow and that set; a capped shadow's sets are judged by what the scope holds, a
    target's own rows read the same for every reader of the key, and a code row is read
    beside the namespaces."""
    from server.core.label_scope import LabelScope

    def row(ns: str = "", label: Any = None, named: str = "ns") -> SimpleNamespace:
        return SimpleNamespace(
            memory_key="r1", namespace=named, _row_namespace=ns, _row_label=label
        )

    def outside(window: list[Any], scopes: Any) -> str:
        return pure.outside_scopes(window, scopes, "ns")

    holder = {
        "ns": LabelScope(targets=("ns",), shadows={"ns~derived": (7,)}),
        "team-a": LabelScope(targets=("team-a",), capped=frozenset({"team-a~derived"})),
    }
    plain = {"ns": LabelScope(targets=("ns",)), "team-a": LabelScope(targets=("team-a",))}
    assert outside([row("ns"), row(), row("ns", (0, (), ())), row("team-a")], plain) == ""
    assert outside([row("ns~derived", (7, (), ()))], holder) == ""
    assert outside([row("ns~derived")], holder) == ""
    assert outside([row("team-a~derived", (9, (), ()))], holder) == ""
    assert outside([row("ns~derived", (8, (), ()))], holder) == "label_set:ns~derived:8"
    assert outside([row("ns~derived")], plain) == "shadow:ns~derived"
    # A leg that read the label but not the namespace it is stored in: the target's shadow.
    assert outside([row("", (7, (), ()))], plain) == "shadow:ns~derived"
    assert outside([SimpleNamespace(label=(7, (), ()), namespace="ns")], plain) == (
        "shadow:ns~derived"
    )
    # A hit of the addressed namespace that names none is the request's, as the search
    # serves it.
    assert outside([row("", (7, (), ()), named="")], plain) == "shadow:ns~derived"
    assert outside([row("", (7, (), ()), named="")], holder) == ""
    # A row of a namespace the key does not read, whether or not it is labelled.
    assert outside([row("team-b")], plain) == "target:team-b"
    assert outside([row("", named="team-b")], holder) == "target:team-b"
    assert outside([row("other~derived")], holder) == "target:other"
    code = SimpleNamespace(memory_key="code:repo/a.py:1", namespace="repo", source="code_index")
    assert outside([code], plain) == ""
    # With no scopes the key reads the request's namespace alone, with no shadow.
    assert outside([row("ns"), row()], None) == ""
    assert outside([row("team-a")], None) == "target:team-a"
    assert outside([row("ns~derived")], None) == "shadow:ns~derived"


def test_evidence_columns_round_trip_and_unhashed_rows_are_unverifiable() -> None:
    ev = _ev(m2=H2, m1=H1)
    cols = ev.columns()
    assert cols == (["ns", "ns"], ["m1", "m2"], [H1, H2])
    assert Evidence.from_columns(*cols) == ev
    assert ev.verifiable
    assert not _ev(m1=H1, m3="0").verifiable
    assert not Evidence({}).verifiable
    assert Evidence.from_columns(["ns"], ["m1", "m2"], [H1]) == Evidence({})


def test_evidence_lists_a_named_row_beside_the_hashed_rows_and_reads_it_back_apart() -> None:
    """A row listed beside the window takes `named` in the hash column, and a pair the
    window holds too is listed once, under its hash. Fails when the columns leave the
    named rows out, when `named` replaces the hash of a pair both hold, or when the read
    keeps a named pair among the hashes."""
    ev = Evidence({("ns", "m1"): H1}, frozenset({("ns", "m3"), ("b", "m4"), ("ns", "m1")}))
    cols = ev.columns()
    assert cols == (["b", "ns", "ns"], ["m4", "m1", "m3"], ["named", H1, "named"])
    read = Evidence.from_columns(*cols)
    assert read.hashes == {("ns", "m1"): H1}
    assert read.named == {("b", "m4"), ("ns", "m3")}
    assert read.verifiable


def test_a_superseded_row_is_listed_under_a_hash_of_its_content_hash_and_its_state() -> None:
    """A row that is not superseded is listed under its content hash, and a superseded
    row under a hash of that with the row that replaced it and the day it was replaced:
    another row or another day gives another hash. A row with no content hash stays
    unhashed whatever its state, so a window that holds one is not verifiable. Fails when
    the hash is the content hash whatever the state, or when a row with no content hash
    is hashed."""
    assert pure.row_sha256(H1) == H1
    assert pure.row_sha256(H1, _STATE) == hashlib.sha256(f"{H1}\n{_STATE}".encode()).hexdigest()
    another_row = "33333333-3333-4333-8333-333333333333 2026-01-05"
    another_day = f"{_REPLACED_BY} 2026-01-06"
    assert len({pure.row_sha256(H1, s) for s in ("", _STATE, another_row, another_day)}) == 4
    assert pure.row_sha256("0", _STATE) == "0" and pure.row_sha256("", _STATE) == ""
    assert not Evidence({("ns", "m1"): pure.row_sha256("0", _STATE)}).verifiable


def test_validity_requires_the_same_keys_with_the_same_hashes() -> None:
    p = _prec()
    assert pure.validity(p, _ev(m1=H1, m2=H2)) == ""
    assert pure.validity(p, _ev(m1=H1, m2="c" * 64)) == "content_changed"
    assert pure.validity(p, _ev(m1=H1)) == "window_changed"  # a key vanished
    assert pure.validity(p, _ev(m1=H1, m2=H2, m3=H1)) == "window_changed"  # a key arrived
    w = [("ns", "m1"), ("ns", "m2"), ("ns", "m3")]
    assert pure.validity(p, _ev(m1=H1, m2=H2), window=w) == "window_changed"  # arrived, no live row
    assert pure.validity(p, _ev(m1=H1), window=w[:2]) == "row_gone"  # in the window, no live row
    assert pure.validity(p, Evidence({})) == "empty_window"
    assert pure.validity(_prec(answer="  "), _ev(m1=H1, m2=H2)) == "empty_answer"
    assert (
        pure.validity(_prec(evidence=_ev(m1="0", m2=H2)), _ev(m1="0", m2=H2))
        == "stored_evidence_unverifiable"
    )


def test_validity_max_age_is_measured_from_the_answers_birth() -> None:
    born = datetime(2026, 9, 12, 8, 0, tzinfo=UTC)
    p = _prec(created_at=born)
    fresh = _ev(m1=H1, m2=H2)
    assert pure.validity(p, fresh, now=born + timedelta(hours=1), max_age_hours=2) == ""
    assert pure.validity(p, fresh, now=born + timedelta(hours=3), max_age_hours=2) == "expired"
    assert pure.validity(p, fresh, now=born + timedelta(days=30), max_age_hours=0) == ""


# ---- repository -----------------------------------------------------------


class _StubCH:
    def __init__(
        self, rows: list[dict[str, Any]] | None = None, one: dict[str, Any] | None = None
    ) -> None:
        self.rows = rows or []
        self.one = one
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.queries.append((sql, params or {}))
        return self.rows

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        self.queries.append((sql, params or {}))
        return self.one

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.queries.append((sql, params or {}))

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.inserts.append((table, rows))


def test_evidence_for_reads_live_rows_by_key_and_keeps_only_the_asked_pairs() -> None:
    ch = _StubCH(
        rows=[
            {"namespace": "ns", "memory_key": "m1", "content_sha256": H1},
            {"namespace": "other", "memory_key": "m1", "content_sha256": H2},  # not asked for
        ]
    )
    ev = asyncio.run(repo.evidence_for("o", [("ns", "m1"), ("ns", "m2")], ch=ch))
    assert ev.hashes == {("ns", "m1"): H1}
    sql, params = ch.queries[0]
    assert "FROM loom.memory FINAL" in sql and "tombstoned_at IS NULL" in sql
    assert "(namespace = {ls_t0:String})" in sql
    assert params == {"org": "o", "ls_t0": "ns", "keys": ["m1", "m2"]}
    assert asyncio.run(repo.evidence_for("o", [], ch=ch)) == Evidence({})


def test_evidence_for_lists_a_superseded_row_under_the_hash_of_its_state() -> None:
    """The read answers the content hash for a row that is not superseded and, for a
    superseded row, the hash of its content hash and its state; a row with no content
    hash stays unhashed, so the evidence is not verifiable. Its statement tests a row's
    time as a search does. Fails when the read lists a superseded row under its content
    hash alone, and when the statement drops the test of a row's time."""
    ch = _StubCH(
        rows=[
            {"namespace": "ns", "memory_key": "m1", "content_sha256": H1, "replaced": ""},
            {"namespace": "ns", "memory_key": "m2", "content_sha256": H2, "replaced": _STATE},
            {"namespace": "ns", "memory_key": "m3", "content_sha256": "0", "replaced": _STATE},
        ]
    )
    ev = asyncio.run(repo.evidence_for("o", [("ns", "m1"), ("ns", "m2"), ("ns", "m3")], ch=ch))
    assert ev.hashes == {
        ("ns", "m1"): H1,
        ("ns", "m2"): pure.row_sha256(H2, _STATE),
        ("ns", "m3"): "0",
    }
    assert not ev.verifiable
    assert reads.CURRENT_ROWS in ch.queries[0][0]


def test_evidence_for_leaves_out_a_row_probation_holds_when_asked() -> None:
    """The same statement reads whether each row is one memory.ask's probation holds; with
    `hold_unattested` such a row is absent, which the validity check reads as a changed
    window, and without it the row is hashed as any other."""
    ch = _StubCH(
        rows=[
            {"namespace": "ns", "memory_key": "m1", "content_sha256": H1, "held": 1},
            {"namespace": "ns", "memory_key": "m2", "content_sha256": H2, "held": 0},
        ]
    )
    idents = [("ns", "m1"), ("ns", "m2")]
    held = asyncio.run(repo.evidence_for("o", idents, hold_unattested=True, ch=ch))
    assert held.hashes == {("ns", "m2"): H2}
    assert asyncio.run(repo.evidence_for("o", idents, ch=ch)).hashes == {
        ("ns", "m1"): H1,
        ("ns", "m2"): H2,
    }
    sql, _params = ch.queries[0]
    assert "(source_class = 'external' AND NOT (verified_by != ''" in sql and "AS held" in sql
    assert len(ch.queries) == 2, "one statement per read"


@pytest.mark.parametrize("held_first", [True, False])
def test_a_pair_one_of_whose_rows_is_held_is_absent_whatever_the_other_holds(
    held_first: bool,
) -> None:
    """A window pair names a key, and two identities can hold rows at it: one `external`
    and unattested, one `asserted`. With `hold_unattested` the pair is absent whichever row
    the statement returns last, so a stored window that read the held row is never matched
    by the other's hash. Fails when the pair takes the kept row's hash."""
    rows = [
        {"namespace": "ns", "memory_key": "m1", "content_sha256": H1, "held": 1},
        {"namespace": "ns", "memory_key": "m1", "content_sha256": H2, "held": 0},
        {"namespace": "ns", "memory_key": "m2", "content_sha256": H2, "held": 0},
    ]
    ch = _StubCH(rows=rows if held_first else [rows[1], rows[0], rows[2]])
    idents = [("ns", "m1"), ("ns", "m2")]
    held = asyncio.run(repo.evidence_for("o", idents, hold_unattested=True, ch=ch))
    assert held.hashes == {("ns", "m2"): H2}


# The shadow of the target `n`, and the requested version of `_SHADOW_ROWS`' set 9 row.
_SHADOW = "n~derived"
_ASKED, _H3 = str(uuid.UUID(int=3)), "c" * 64


def _memory_row(
    key: str, namespace: str, sha: str, actor: str, label: int = 0, *, n: int
) -> dict[str, Any]:
    return {
        "org": "o", "namespace": namespace, "agent": "a", "user_id": "-",
        "session_id": "-", "memory_key": key, "memory_id": str(uuid.UUID(int=n)),
        "version": 1, "actor": actor, "content_sha256": sha, "label_set_id": label,
        "input_namespaces": ["r1#0"] if label else [],
    }  # fmt: skip


# A window over the target's row and three shadow rows: the caller `sa:x`'s and another
# writer's of set 7, and another writer's of set 9.
_SHADOW_ROWS = [
    _memory_row("k0", "n", H1, "sa:y", n=4),
    _memory_row("mine", _SHADOW, H2, "sa:x", 7, n=1),
    _memory_row("theirs", _SHADOW, H1, "sa:y", 7, n=2),
    _memory_row("asked", _SHADOW, _H3, "sa:y", 9, n=3),
]
_SHADOW_IDENTS = [("n", "k0"), (_SHADOW, "mine"), (_SHADOW, "theirs"), (_SHADOW, "asked")]


def _evidence_under(
    monkeypatch: pytest.MonkeyPatch,
    scope: Any,
    rows: list[dict[str, Any]] = _SHADOW_ROWS,
    idents: list[tuple[str, str]] = _SHADOW_IDENTS,
    *,
    hold_unattested: bool = False,
) -> Evidence:
    """`evidence_for` of `idents` on clickhouse-local over `rows`, under the label scope
    `scope`, with the probation hold when `hold_unattested`."""
    from server.core import label_scope
    from tests.unit.item_link_rows import insert_sql

    async def loaded(org: str, targets: Any) -> Any:
        return scope

    monkeypatch.setattr(label_scope, "scope", loaded)
    ddl = clickhouse_local.ddl("memory")
    ch = clickhouse_local.LocalCH(ddl, insert_sql("loom.memory", rows))
    return asyncio.run(repo.evidence_for("o", idents, hold_unattested=hold_unattested, ch=ch))  # type: ignore[arg-type]


@needs_clickhouse
def test_evidence_for_hashes_the_callers_own_row_of_a_per_item_set_under_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request whose per-item rows are its own (`Rows.OWN`) reads set 7, which carries
    items, on the caller's own rows. A window holding the caller's row of it is one the
    precedent's scopes read (`outside_scopes`), so its evidence is read: the caller's own
    row is hashed and another writer's row of set 7 is absent. Fails when the read names
    no table, where `own` reads as `none` and the caller's own row is absent too, so the
    answer is never stored."""
    from server.core import per_item_scope
    from server.core.label_scope import LabelScope
    from server.core.per_item_scope import Items, PerItemScope, Rows

    sets = {_SHADOW: frozenset({7})}
    scope = LabelScope(
        targets=("n",), shadows={_SHADOW: (7,)}, per_item=sets, own_actor="sa:x", loaded=sets
    )
    hit = SimpleNamespace(
        memory_key="mine", namespace="n", _row_namespace=_SHADOW, _row_label=(7, (), ())
    )
    assert pure.outside_scopes([hit], {"n": scope}, "n") == ""
    with per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.OWN, own_actor="sa:x")):
        ev = _evidence_under(monkeypatch, scope)
    assert ev.hashes == {("n", "k0"): H1, (_SHADOW, "mine"): H2}


@needs_clickhouse
def test_evidence_for_hashes_the_callers_own_row_of_a_set_read_on_its_own_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a scope that reads set 7 on the caller's own rows alone
    (`LabelScope.own_only`) and is named by an open publication request for the row of
    set 9: the caller's own row is hashed, another writer's row of set 7 is absent, and so
    is the requested version, which no search serves. Fails when the read names no table,
    which leaves the caller's own row out, or when it reads requested versions."""
    from server.core.label_scope import LabelScope, RequestedRow

    scope = LabelScope(
        targets=("n",),
        org="o",
        own_only={_SHADOW: frozenset({7})},
        own_actor="sa:x",
        loaded={_SHADOW: frozenset({7, 9})},
        requested={_SHADOW: (RequestedRow(_ASKED, 9, _H3, "n"),)},
    )
    ev = _evidence_under(monkeypatch, scope)
    assert ev.hashes == {("n", "k0"): H1, (_SHADOW, "mine"): H2}


def _timed_row(key: str, sha: str, *, n: int, **columns: Any) -> dict[str, Any]:
    """A row of the namespace `n` with the columns a read takes its state and its time
    from: active, updated on 2026-02-03 and with no expiry or stated validity, unless
    `columns` say otherwise."""
    return {
        **_memory_row(key, "n", sha, "sa:y", n=n),
        "status": "active", "superseded_by": "", "invalid_at": None,
        "updated_at": "2026-02-03 10:00:00", "expires_at": None, "valid_to": None,
        **columns,
    }  # fmt: skip


@needs_clickhouse
def test_evidence_for_reads_a_rows_state_and_time_from_its_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the table's own columns: an active or conflicted row is listed under its
    content hash; a superseded row under the hash of its content hash, the row that
    replaced it and the day it became invalid; a superseded row that names neither under
    the day it was updated; a row past its expiry or its stated validity is absent, and
    one with both ahead is listed. Fails when the statement reads no state, reads one
    for a row that is not superseded, reads the day from another column than the first
    of `invalid_at`, `updated_at` and `created_at` the row holds, or drops the test of a
    row's time."""
    from server.core.label_scope import LabelScope

    past, ahead = "2020-01-01 00:00:00", "2099-01-01 00:00:00"
    rows = [
        _timed_row("k0", H1, n=1),
        _timed_row(
            "old", H2, n=2,
            status="superseded", superseded_by=_REPLACED_BY, invalid_at="2026-01-05 10:00:00",
        ),
        _timed_row("older", H1, n=3, status="superseded"),
        _timed_row("expired", H1, n=4, expires_at=past),
        _timed_row("ended", H1, n=5, valid_to=past),
        _timed_row("timed", H2, n=6, expires_at=ahead, valid_to=ahead),
        _timed_row("both", H2, n=7, status="conflicted"),
    ]  # fmt: skip
    idents = [("n", str(row["memory_key"])) for row in rows]
    ev = _evidence_under(monkeypatch, LabelScope(targets=("n",)), rows, idents)
    assert ev.hashes == {
        ("n", "k0"): H1,
        ("n", "old"): pure.row_sha256(H2, _STATE),
        ("n", "older"): pure.row_sha256(H1, " 2026-02-03"),
        ("n", "timed"): H2,
        ("n", "both"): H2,
    }


@needs_clickhouse
@pytest.mark.parametrize("column", ["valid_to", "expires_at"])
def test_evidence_for_reads_a_held_row_past_its_time_under_the_hold_alone(
    monkeypatch: pytest.MonkeyPatch, column: str
) -> None:
    """The key `k0` holds a row of each of two identities: the row of `u1` is one
    probation holds (`external`, no attestation) and is past its `valid_to` or its
    `expires_at`, and the row of `u2` is inside its time. The key `old` holds one row,
    held and past its time as the row of `u1` is, and the key `ended` one row past its
    time that probation does not hold. The key `kept` holds a row inside its time, and
    another org holds a row at it, held and past its time. With `hold_unattested` the
    read answers the pair of `kept` alone, and without it those of `k0` and `kept`,
    each under the content hash of its row inside its time. Fails when the statement
    tests the time of a row probation holds under the hold, reads a row past its time
    without the hold or one probation does not hold under it, or reads a held row of
    another org."""
    from server.core.label_scope import LabelScope

    held_past = {"user_id": "u1", "source_class": "external", column: "2020-01-01 00:00:00"}
    rows = [
        _timed_row("k0", H1, n=1, **held_past),
        _timed_row("k0", H2, n=2, user_id="u2", source_class="asserted"),
        _timed_row("old", H1, n=3, **held_past),
        _timed_row("ended", H2, n=4, **{**held_past, "source_class": "asserted"}),
        _timed_row("kept", H2, n=5, user_id="u2", source_class="asserted"),
        {**_timed_row("kept", H1, n=6, **held_past), "org": "p"},
    ]
    scope, idents = LabelScope(targets=("n",)), [("n", k) for k in ("k0", "old", "ended", "kept")]
    held = _evidence_under(monkeypatch, scope, rows, idents, hold_unattested=True)
    assert held.hashes == {("n", "kept"): H2}
    assert _evidence_under(monkeypatch, scope, rows, idents).hashes == {
        ("n", "k0"): H2,
        ("n", "kept"): H2,
    }


def test_lookup_store_and_touch_round_trip_through_the_row_shape() -> None:
    ch = _StubCH()
    asyncio.run(
        repo.store(
            org="o",
            namespace="ns",
            precedent_key="k" * 64,
            question="q",
            shape_sha256="s" * 64,
            answer="Blue [m1].",
            cited_keys=["m1"],
            evidence=_ev(m1=H1, m2=H2),
            synth_model="gpt-x",
            ch=ch,
        )
    )
    table, rows = ch.inserts[0]
    assert (
        table == repo.TABLE
        and rows[0]["window_keys"] == ["m1", "m2"]
        and rows[0]["reuse_count"] == 0
    )
    stored = dict(rows[0], created_at=datetime(2026, 9, 12, 8, 0))
    ch = _StubCH(one=stored)
    p = asyncio.run(repo.lookup("o", "ns", "k" * 64, ch=ch))
    assert p is not None and p.answer == "Blue [m1]." and p.evidence == _ev(m1=H1, m2=H2)
    assert p.created_at == datetime(2026, 9, 12, 8, 0, tzinfo=UTC) and p.synth_model == "gpt-x"
    assert "FINAL" in ch.queries[0][0] and ch.queries[0][1]["pk"] == "k" * 64
    asyncio.run(repo.touch(org="o", namespace="ns", prec=p, ch=ch))
    touched = ch.inserts[0][1][0]
    assert touched["reuse_count"] == 1 and touched["created_at"] == datetime(2026, 9, 12, 8, 0)
    assert touched["last_reused_at"] is not None
    assert asyncio.run(repo.lookup("o", "ns", "zz", ch=_StubCH(one=None))) is None


def test_a_stored_row_keeps_its_named_rows_through_a_lookup_and_a_touch() -> None:
    """A precedent stored with rows listed beside its window writes them in the three
    window columns, a lookup reads them back apart from the hashed rows, and a touch
    writes the same three columns. Fails when a touch writes the hashed rows alone: a
    reused row would then list fewer keys than the row it replaces."""
    listed = (["b", "ns", "ns", "ns"], ["m4", "m1", "m2", "m3"], ["named", H1, H2, "named"])
    ch = _StubCH()
    asyncio.run(
        repo.store(
            org="o",
            namespace="ns",
            precedent_key="k" * 64,
            question="q",
            shape_sha256="s" * 64,
            answer="Blue [m1].",
            cited_keys=["m1"],
            evidence=Evidence({("ns", "m1"): H1, ("ns", "m2"): H2}, _NAMED),
            ch=ch,
        )
    )
    [(_table, [stored])] = ch.inserts
    assert (stored["window_namespaces"], stored["window_keys"], stored["window_sha256"]) == listed
    ch = _StubCH(one=dict(stored, created_at=datetime(2026, 9, 12, 8, 0)))
    p = asyncio.run(repo.lookup("o", "ns", "k" * 64, ch=ch))
    assert p is not None and p.evidence.hashes == {("ns", "m1"): H1, ("ns", "m2"): H2}
    assert p.evidence.named == _NAMED
    asyncio.run(repo.touch(org="o", namespace="ns", prec=p, ch=ch))
    [(_table, [touched])] = ch.inserts
    assert touched["reuse_count"] == 1
    assert (
        touched["window_namespaces"],
        touched["window_keys"],
        touched["window_sha256"],
    ) == listed


# ---- through the handler --------------------------------------------------


@pytest.fixture
def prec_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    import server.llm.client as llm_client
    import server.memory.app.search as hsearch
    import server.observability.budget as budget
    from server.settings import settings
    from tests.unit.test_memory_ask import _FakeLLM, _hit, _search_output

    env = SimpleNamespace()
    env.llm = _FakeLLM("Your favorite color is blue [m1].")
    env.hits = [_hit("m1", excerpt="favorite color: blue"), _hit("m2", excerpt="lives in Oslo")]
    env.hashes = {"m1": H1, "m2": H2}
    env.held: set[str] = set()  # the rows the stored read names probationary
    env.evidence_reads: list[list[str]] = []  # the keys each read of the rows' hashes asked for
    # The classes the active typed records at a key store, and how often they were read.
    env.records: dict[str, list[str]] = {}
    env.record_reads = 0
    env.stored: dict[str, dict[str, Any]] = {}
    env.inserts: list[dict[str, Any]] = []

    async def fake_search(search_input: Any):
        return _search_output(list(env.hits))

    async def fake_over_cap(org: str, ns: str, *, user_id: str = "") -> bool:
        return False

    def replaced(key: str) -> str:
        """What the row at `key` holds of its state, as the hit of that key serves it:
        the row that replaced it and the day, '' for a row that is not superseded."""
        for hit in env.hits:
            if hit.memory_key == key and getattr(hit, "status", "") == "superseded":
                return f"{hit.superseded_by or ''} {str(hit.superseded_at or '')[:10]}"
        return ""

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            keys = (params or {}).get("keys", [])
            if "loom.memory_records" in sql:
                env.record_reads += 1
                return [
                    {"evidence_key": k, "classes": list(classes)}
                    for k, classes in env.records.items()
                    if k in keys
                ]
            env.evidence_reads.append(list(keys))
            return [
                {
                    "namespace": "ns",
                    "memory_key": k,
                    "content_sha256": env.hashes[k],
                    "held": int(k in env.held),
                    "replaced": replaced(k),
                }
                for k in keys
                if k in env.hashes
            ]

        async def query_one(self, sql: str, params: dict[str, Any] | None = None):
            return env.stored.get((params or {}).get("pk", ""))

        async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
            return None

        async def insert(
            self, table: str, rows: list[dict[str, Any]], settings: Any = None
        ) -> None:
            for r in rows:
                env.inserts.append(r)
                env.stored[r["precedent_key"]] = dict(r)

    monkeypatch.setattr(hsearch, "handle_memory_search", fake_search)
    monkeypatch.setattr(budget, "namespace_over_cap", fake_over_cap)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: env.llm)
    monkeypatch.setattr(repo, "_default_client", lambda: _CH())
    monkeypatch.setattr(settings, "memory_ask_precedents", True)
    monkeypatch.setattr("server.memory.app.ask.handler._schedule_cited_used", lambda *a, **k: None)
    # A store that answers: a read that fails here would make every answer a fallback's.
    from server.memory.app.ask.context_blocks import AskKnowledge

    async def no_pending(**_k: Any) -> int:
        return 0

    async def no_knowledge(*_a: Any, **_k: Any) -> AskKnowledge:
        return AskKnowledge()

    monkeypatch.setattr("server.memory.app.pending_disclosure.pending_extraction", no_pending)
    monkeypatch.setattr("server.memory.app.ask.pipeline.knowledge_passages", no_knowledge)
    return env


async def _shape(asked: MemoryAskInput, under: Any) -> str:
    """The shape of `asked` under the settings `under`, hashed by an ask that read the
    probation hold on, as it is by default."""
    from server.memory.app.ask.handler import ask_shape_sha256

    return await ask_shape_sha256(asked, under, held_out=True)


async def _ask(**overrides: Any):
    from tests.unit.test_memory_ask import _run

    out = await _run(**overrides)
    # drain the fire-and-forget store/touch tasks
    for _ in range(5):
        await asyncio.sleep(0)
    return out


@pytest.mark.asyncio
async def test_second_identical_ask_is_served_from_the_precedent_without_an_llm_call(
    prec_env,
) -> None:
    first = await _ask()
    assert first.source == "synthesized" and len(prec_env.llm.calls) == 1
    assert len(prec_env.inserts) == 1
    row = prec_env.inserts[0]
    assert row["cited_keys"] == ["m1"] and row["window_keys"] == ["m1", "m2"]
    assert row["window_sha256"] == [H1, H2] and row["question"] == "what is my favorite color"

    second = await _ask(query="What is my favorite color?")  # same question, normalised
    assert second.source == "precedent"
    assert second.answer == first.answer and second.memory_keys == ["m1"]
    assert second.route_reason == "precedent:reused=1"
    assert len(prec_env.llm.calls) == 1  # no second synthesis
    assert prec_env.inserts[-1]["reuse_count"] == 1  # the reuse was recorded


@pytest.mark.asyncio
async def test_an_edited_memory_or_a_changed_window_misses_and_synthesizes_again(prec_env) -> None:
    from tests.unit.test_memory_ask import _hit

    await _ask()
    prec_env.hashes["m2"] = "c" * 64  # m2 edited
    out = await _ask()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 2
    prec_env.hits.append(_hit("m3", excerpt="new fact"))  # a key arrived
    out = await _ask()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 3


@pytest.mark.asyncio
async def test_a_different_shape_is_a_different_precedent(prec_env) -> None:
    await _ask()
    out = await _ask(top_k=7)
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 2


@pytest.mark.asyncio
async def test_a_changed_answer_policy_setting_misses_the_precedent(
    prec_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_ask_world_knowledge", "allow")
    await _ask()
    monkeypatch.setattr(settings, "memory_ask_world_knowledge", "forbid")
    out = await _ask()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 2
    # Retrieval's fusion weights shape the window too.
    monkeypatch.setattr(settings, "memory_rrf_lexical_weight_floor", 0.3)
    out = await _ask()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 3
    # The precedent settings only decide reuse; they leave the stored answer valid.
    monkeypatch.setattr(settings, "memory_ask_precedents_max_age_hours", 48)
    out = await _ask()
    assert out.source == "precedent" and len(prec_env.llm.calls) == 3


@pytest.mark.asyncio
async def test_unhashed_rows_never_anchor_a_precedent(prec_env) -> None:
    prec_env.hashes["m2"] = "0"
    await _ask()
    assert prec_env.inserts == []
    out = await _ask()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 2


@pytest.mark.asyncio
async def test_flag_off_and_per_request_false_are_strict_noops(
    prec_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    await _ask(precedents=False)
    assert prec_env.inserts == []
    monkeypatch.setattr(settings, "memory_ask_precedents", False)
    await _ask()
    assert prec_env.inserts == [] and len(prec_env.llm.calls) == 2
    # per-request True opts in over the off flag
    await _ask(precedents=True)
    assert len(prec_env.inserts) == 1


@pytest.mark.asyncio
async def test_a_window_row_whose_upstream_changed_is_named_and_keeps_no_precedent(
    prec_env,
) -> None:
    """A row a memory it rests on changed under (`upstream_changed`) is marked in the
    synthesis window and named in `upstream_changed_keys`. The answer written over it
    neither reuses the precedent the same window stored before the change, nor is stored:
    settling the note changes no row of the window."""
    first = await _ask()
    assert first.upstream_changed_keys == [] and len(prec_env.inserts) == 1
    prec_env.hits[0].upstream_changed = True
    out = await _ask()
    assert out.source == "synthesized" and len(prec_env.llm.calls) == 2
    assert len(prec_env.inserts) == 1
    assert out.upstream_changed_keys == ["m1"]
    window = prec_env.llm.calls[-1][1]
    line = next(ln for ln in window.splitlines() if "[m1]" in ln)
    assert "rests on a memory that changed after this one was written" in line
    assert "rests on a memory that changed" not in next(
        ln for ln in window.splitlines() if "[m2]" in ln
    )


@pytest.mark.asyncio
async def test_an_ask_with_run_notes_neither_stores_nor_reuses_a_precedent(
    prec_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No precedent's key or evidence names the notes its prompt held. The mid answer
    cites nothing, so the one served is the escalated one."""
    import server.llm.client as llm_client
    import server.memory.app.search as hsearch
    import server.memory.app.working_memory as working_memory
    from tests.unit.test_memory_ask import _FakeLLM, _search_output

    found = _search_output(prec_env.hits).model_copy(update={"retrieval_risk": "high"})
    notes = AsyncMock(return_value="Goal: repaint the door")
    monkeypatch.setattr(hsearch, "handle_memory_search", AsyncMock(return_value=found))
    monkeypatch.setattr(working_memory, "render_run_blocks", notes)
    monkeypatch.setattr(llm_client, "get_llm_client_for_model", lambda model: _FakeLLM("Blue."))
    mid = {"mid_model": "mid", "mid_routes": "uncertain"}

    noted = await _ask(run_id="run-1", **mid)
    assert noted.escalated and prec_env.inserts == []
    plain = await _ask(**mid)
    assert plain.escalated and len(prec_env.inserts) == 1
    again = await _ask(run_id="run-1", **mid)
    assert again.escalated and len(prec_env.inserts) == 1


@pytest.mark.asyncio
async def test_an_answer_a_fallback_served_is_no_precedent(
    prec_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its reuse would serve the smaller answer without the `degraded` that named it."""
    import server.memory.app.search as hsearch
    from server.observability import degradations
    from tests.unit.test_memory_ask import _search_output

    async def degraded_search(search_input: Any):
        degradations.partial("memory.search", "lexical_leg_dropped", ConnectionError())
        return _search_output(list(prec_env.hits))

    monkeypatch.setattr(hsearch, "handle_memory_search", degraded_search)
    degradations.begin()
    out = await _ask()
    assert out.source == "synthesized" and prec_env.inserts == []


@pytest.mark.asyncio
async def test_an_answer_whose_code_search_cut_its_literal_read_is_no_precedent(
    prec_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cut names nothing, but a later ask's grounding may read the definition it
    dropped, so the answer is not kept for reuse."""
    import server.memory.app.code_grounding as grounding
    from server.code.app.search import definitions
    from server.observability import degradations

    class _Slow:
        async def literal_function_chunks(self, *a: Any, **k: Any) -> list[Any]:
            await asyncio.sleep(60)
            return []

    async def grounded(query: str, search_input: Any, pool: list[Any], settings: Any):
        with degradations.unit():  # the code.search run the grounding calls
            work: dict[str, int] = {}
            literal = ["quota-exceeded"]
            await definitions._literal_leg(
                _Slow(),
                "o",
                "n",
                "m",
                literal,
                seconds=0.001,
                work=work,
                path_prefix="",
                scope=None,
            )
        return pool

    monkeypatch.setattr(grounding, "apply_code_grounding", grounded)
    degradations.begin()
    out = await _ask()
    assert out.source == "synthesized" and prec_env.inserts == []
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_an_answer_whose_code_grant_was_unread_is_no_precedent(
    prec_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound code index's grant could not be read, so the answer lacks the grounding
    the caller may be allowed: it says so and is not stored."""
    import server.auth.authz as authz
    from server.observability import degradations
    from server.settings import settings

    async def _unverified(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(settings, "memory_ask_code_namespace", "code-x")
    monkeypatch.setattr(authz, "row_reach", _unverified)
    degradations.begin()
    out = await _ask()
    assert out.source == "synthesized" and prec_env.inserts == []
    assert "identity: code_grounding_unverified" in degradations.current()


@pytest.mark.asyncio
async def test_uncited_or_hedged_answers_are_not_stored(prec_env) -> None:
    prec_env.llm._text = "I have no memory of your favorite color."
    await _ask()
    assert prec_env.inserts == []
    prec_env.llm._text = "Blue, probably."  # no [key] marker
    await _ask()
    assert prec_env.inserts == []


async def test_ask_shape_carries_the_user_and_session_the_read_filters_on() -> None:
    from server.settings import settings
    from tests.unit.test_memory_ask import _input

    base = await _shape(_input(), settings)
    assert base == await _shape(
        _input(query="something else", org="o2", namespace="n2", run_id="-"), settings
    )
    # A run the ask filters on is part of the shape: its own precedent.
    assert base != await _shape(_input(run_id="r1"), settings)
    # A body user filters the read under namespace scope too: its own precedent.
    assert base != await _shape(_input(user_id="alice"), settings)
    assert await _shape(_input(user_id="alice"), settings) != await _shape(
        _input(user_id="bob"), settings
    )
    assert base != await _shape(_input(top_k=7), settings)
    assert base != await _shape(_input(search_mode="semantic"), settings)
    own = await _shape(_input(read_scope="own_user", user_id="alice"), settings)
    assert own != await _shape(_input(read_scope="own_user", user_id="bob"), settings)


async def test_ask_shape_hashes_only_the_settings_off_their_default() -> None:
    """A setting at its default leaves the shape as it was, so a release that adds one
    keeps the stored precedents; a value off the default is a different shape."""
    from server.settings import Settings
    from tests.unit.test_memory_ask import _input

    base = Settings(_env_file=None)  # type: ignore[call-arg]
    at_default = base.model_copy(update={"memory_ask_world_knowledge": "forbid"})
    allow = base.model_copy(update={"memory_ask_world_knowledge": "allow"})
    assert Settings.model_fields["memory_ask_world_knowledge"].default == "forbid"
    assert await _shape(_input(), base) == await _shape(_input(), at_default)
    assert await _shape(_input(), base) != await _shape(_input(), allow)
    # At every default the digest is the request's, its label scope's, the mark of the
    # probation hold and the marks that are always set alone, with no settings key: a
    # release that adds a setting keeps the stored precedents.
    excluded = {"query", "org", "namespace", "run_id", "precedents", "user_id", "session_id"}
    request = _input().model_dump(exclude=excluded, exclude_defaults=True)
    request["label_scope"] = {"beside": []}
    request["held_turns"] = True
    request["read_no_turn"] = True
    request["side_reads_in_bounds"] = True
    request["side_reads_in_every_bound"] = True
    request["ranked_rows_in_scope"] = True
    canonical = json.dumps(request, sort_keys=True, default=str, separators=(",", ":"))
    assert await _shape(_input(), base) == hashlib.sha256(canonical.encode()).hexdigest()


async def test_ask_shape_marks_the_probation_hold() -> None:
    """While probation holds rows out the shape carries a mark, so the key of an answer
    stored by a build that held no raw turn out, which hashed none, matches no ask made
    under the hold; with the hold off the shape carries the setting's value and no such
    mark. The hold hashed is the one the ask read (`held_out`), whatever the live setting
    reads when the shape is hashed. Fails when an answer such a build wrote from an
    `external` turn is served under the hold, or when the shape reads the setting again."""
    from server.memory.app.ask.handler import ask_shape_sha256
    from server.settings import Settings
    from tests.unit.test_memory_ask import _input

    def digest(shape: dict[str, Any]) -> str:
        canonical = json.dumps(shape, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    hold_on = Settings(_env_file=None)  # type: ignore[call-arg]
    hold_off = hold_on.model_copy(update={"memory_ask_exclude_unverified_external": False})
    excluded = {"query", "org", "namespace", "run_id", "precedents", "user_id", "session_id"}
    unmarked = _input().model_dump(exclude=excluded, exclude_defaults=True)
    unmarked["label_scope"] = {"beside": []}
    unmarked["read_no_turn"] = True
    unmarked["side_reads_in_bounds"] = True
    unmarked["side_reads_in_every_bound"] = True
    unmarked["ranked_rows_in_scope"] = True
    marked = digest({**unmarked, "held_turns": True})
    off = digest({**unmarked, "settings": {"memory_ask_exclude_unverified_external": False}})
    assert marked != digest(unmarked) != off
    for live in (hold_on, hold_off):
        assert await ask_shape_sha256(_input(), live, held_out=True) == marked
        assert await ask_shape_sha256(_input(), live, held_out=False) == off


async def test_a_precedent_is_keyed_apart_from_one_stored_by_the_rows_of_its_window_alone() -> None:
    """Every shape a precedent is keyed by carries the mark that the scopes of its key
    read every ranked row of its ask, the rows its window leaves out among them. A build
    that reads the rows of the window alone against those scopes hashes the same shape
    without the mark, so its precedents are matched by no ask of this build, and this
    build's by none of its asks. Fails when the shape of an ask is the one such a build
    hashes for it."""
    from server.core.label_scope import LabelScope
    from server.memory.app.ask.handler import ask_shape_sha256
    from server.settings import Settings

    def digest(shape: dict[str, Any]) -> str:
        canonical = json.dumps(shape, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    asked = MemoryAskInput(org="o", namespace="ns", agent="a", query="what did we decide?")
    scopes = {"ns": LabelScope(targets=("ns",))}
    live = Settings(_env_file=None)  # type: ignore[call-arg]
    excluded = {"query", "org", "namespace", "run_id", "precedents", "user_id", "session_id"}
    unmarked = asked.model_dump(exclude=excluded, exclude_defaults=True)
    unmarked["label_scope"] = {"beside": []}
    unmarked["held_turns"] = True
    unmarked["read_no_turn"] = True
    unmarked["side_reads_in_bounds"] = True
    unmarked["side_reads_in_every_bound"] = True
    hashed = await ask_shape_sha256(asked, live, scopes, held_out=True)
    assert hashed == digest({**unmarked, "ranked_rows_in_scope": True})
    assert hashed != digest(unmarked)


@pytest.mark.asyncio
async def test_an_ask_reads_the_probation_hold_once_for_its_key_and_its_legs(
    prec_env, settings_override, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold is a live setting an ask reads once. The second ask here starts with it
    on and an override turns it off right after the stored answer's key is hashed: that
    key is the one an ask made wholly under the hold hashes, the pool still holds the
    unattested `external` row out, and each reader that takes the hold is handed it as
    on. Fails when a leg reads the setting again."""
    from server.memory.app import deep_evidence, precedents
    from server.memory.app.ask import handler
    from server.settings import settings
    from tests.unit.test_memory_ask import _hit

    assert settings.memory_ask_exclude_unverified_external is True
    page = _hit("vendor_page", excerpt="the vendor page says green")
    prec_env.hits.append(page.model_copy(update={"source_class": "external"}))
    hash_key = handler._ask_precedent
    shapes: list[str] = []
    handed: dict[str, bool] = {}

    async def keyed(*args: Any, **kwargs: Any) -> Any:
        key, shape, scopes = await hash_key(*args, **kwargs)
        shapes.append(shape)
        if len(shapes) == 2:
            settings_override(memory_ask_exclude_unverified_external=False)
        return key, shape, scopes

    def recording(name: str, result: Any) -> Any:
        async def read(*_args: Any, held_out: bool, **_kwargs: Any) -> Any:
            handed[name] = held_out
            return result

        return read

    monkeypatch.setattr(handler, "_ask_precedent", keyed)
    monkeypatch.setattr(precedents, "fast_reuse", recording("served before retrieval", None))
    monkeypatch.setattr(precedents, "reuse", recording("served for the window", None))
    monkeypatch.setattr(deep_evidence, "fetch_raw_evidence", recording("deep pass", []))

    await _ask(depth="raw")
    assert set(handed.values()) == {True} and len(handed) == 3
    handed.clear()
    out = await _ask(depth="raw")
    assert settings.memory_ask_exclude_unverified_external is False
    assert handed == {
        "served before retrieval": True,
        "served for the window": True,
        "deep pass": True,
    }
    assert [h.memory_key for h in out.results] == ["m1", "m2"]
    assert not any("vendor page" in user for _system, user in prec_env.llm.calls)
    await _ask(depth="raw")
    under_the_hold, overridden, hold_off = shapes
    assert overridden == under_the_hold != hold_off


def test_a_label_scope_shapes_a_precedent_as_stored_precedents_were_hashed() -> None:
    """Fails when the JSON of a scope that is not plain changes, such as `admit`'s entries
    nested another way: every precedent stored under such a scope would stop matching. The
    order of the person entries across processes is `test_label_scope`'s digest test."""
    from server.core.label_scope import AdmitContext, LabelScope
    from server.memory.app.ask.handler import _label_shape

    held = frozenset({"g2#0", "g1#0"})
    admit = AdmitContext(
        allowed=held, reader="p@o.test", bot="bot", audience="user:p@o.test", writer="bot:fam"
    )
    scope = LabelScope(
        targets=("a",), shadows={"a~derived": (5,)}, allowed=held, org="o", admit=admit
    )
    shape = json.dumps(_label_shape("a", {"a": scope}), sort_keys=True, separators=(",", ":"))
    assert shape == (
        '{"scopes":[[["a"],[],false,[["a~derived",[5]]],["g1#0","g2#0"],[],"o",'
        '[["g1#0","g2#0"],[["user:p@o.test","user:p@o.test/bot"],"user:p@o.test/"],'
        '"user:bot:fam#kept"],[],[],"",null]]}'
    )


@pytest.mark.asyncio
async def test_cited_used_credit_fires_for_a_precedent(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.ask import handler as ask_mod
    from server.memory.store import usage as usage

    seen: list[dict[str, Any]] = []

    async def fake(org: str, ns_keys: dict[str, list[str]], **kw: Any) -> None:
        seen.append(ns_keys)

    monkeypatch.setattr(usage, "record_usage_for_keys", fake)
    hits = [
        SimpleNamespace(memory_key="m1", namespace=""),
        SimpleNamespace(memory_key="m2", namespace=""),
    ]
    res = SimpleNamespace(source="precedent", abstain=False, answer="Blue [m1].", results=hits)
    # A named reader: `*` is a measurement label and credits nothing.
    ask_mod._schedule_cited_used(
        MemoryAskInput(org="o", namespace="ns", agent="reader", query="q"), res
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert seen == [{"ns": ["m1"]}]


def test_namespace_erasure_covers_precedents() -> None:
    from server.erasure.store import census as erasure_census
    from server.erasure.store import steps_graph as graph_steps

    assert "loom.memory_ask_precedents" in erasure_census.census_tables("namespace")
    # The user scope reaches precedents through their window keys
    assert "loom.memory_ask_precedents" in erasure_census.census_tables("user_id")
    ch = _StubCH()
    n = asyncio.run(graph_steps.delete_ask_precedents_by_namespace("o", "ns", ch=ch))
    assert n >= 0
    assert any("loom.memory_ask_precedents" in sql for sql, _ in ch.queries)


def test_non_memory_planes_are_hashed_from_their_excerpt_and_do_not_block_the_store() -> None:
    from server.memory.domain.precedents import local_evidence, merge, validity, window_identity

    w = [
        SimpleNamespace(memory_key="m1", namespace="", source="fact", content_excerpt="a"),
        SimpleNamespace(
            memory_key="code:repo/README.md:1",
            namespace="",
            source="code_index",
            content_excerpt="# README",
        ),
        SimpleNamespace(
            memory_key="sess-9", namespace="", source="summary", content_excerpt="digest"
        ),
    ]
    assert window_identity(w, "ns") == [("ns", "m1")]  # only the memory row
    loc = local_evidence(w)
    assert set(loc.hashes) == {("#code_index", "code:repo/README.md:1"), ("#summary", "sess-9")}
    assert loc.verifiable
    db = Evidence({("ns", "m1"): H1})
    stored = merge(db, loc)
    p = Precedent(
        precedent_key="k" * 64, question="q", answer="A [m1].", cited_keys=["m1"], evidence=stored
    )
    window = window_identity(w, "ns") + sorted(loc.hashes)
    assert validity(p, merge(db, loc), window=window) == ""
    # the code row's excerpt changed → the window changed
    w[1].content_excerpt = "# README v2"
    assert validity(p, merge(db, local_evidence(w)), window=window) == "content_changed"


@pytest.mark.asyncio
async def test_store_proceeds_with_a_code_row_in_the_window(prec_env) -> None:
    from tests.unit.test_memory_ask import _hit

    code_hit = _hit("code:repo/README.md:1", excerpt="# README")
    code_hit.source = "code_index"
    prec_env.hits.append(code_hit)
    first = await _ask()
    assert first.source == "synthesized" and len(prec_env.inserts) == 1
    row = prec_env.inserts[0]
    assert (
        "#code_index" in row["window_namespaces"] and "code:repo/README.md:1" in row["window_keys"]
    )
    second = await _ask()
    assert second.source == "precedent"


# ---- fast path: served before retrieval when nothing moved --


def _fast_prec(**kw: Any) -> Precedent:
    kw.setdefault("retrieved_at", datetime(2026, 9, 12, 8, 0, tzinfo=UTC))
    return _prec(**kw)


def test_fast_eligibility_needs_a_retrieval_time_a_covered_window_and_a_young_row() -> None:
    now = datetime(2026, 9, 12, 8, 30, tzinfo=UTC)
    assert pure.fast_eligibility(_fast_prec(), now=now) == ""
    assert pure.fast_eligibility(_prec(), now=now) == "no_retrieved_at"
    epoch = _prec(retrieved_at=datetime(1970, 1, 1, tzinfo=UTC))
    assert pure.fast_eligibility(epoch, now=now) == "no_retrieved_at"
    old = _fast_prec(retrieved_at=datetime(2026, 9, 12, 6, 0, tzinfo=UTC))
    assert pure.fast_eligibility(old, now=now, max_age_hours=1) == "rank_drift_bound"
    assert pure.fast_eligibility(old, now=now, max_age_hours=0) == ""
    covered = _fast_prec(evidence=Evidence({("ns", "m1"): H1, ("#summary", "s1"): H2}))
    assert pure.fast_eligibility(covered, now=now) == ""
    code = _fast_prec(evidence=Evidence({("ns", "m1"): H1, ("#code_index", "c1"): H2}))
    assert pure.fast_eligibility(code, now=now) == "uncovered_plane:code_index"
    assert pure.fast_eligibility(_fast_prec(answer=" "), now=now) == "empty_answer"


def test_fast_namespaces_are_the_requests_the_keys_every_cited_rows_and_their_shadows() -> None:
    p = _fast_prec(evidence=Evidence({("ns", "m1"): H1, ("other", "m2"): H2, ("#chunk", "c"): H1}))
    assert pure.fast_namespaces(p, "ns") == ["ns", "ns~derived", "other", "other~derived"]
    labelled = _fast_prec(evidence=Evidence({("other~derived", "m2"): H2}))
    assert pure.fast_namespaces(labelled, "ns", ["ns", "team-a"]) == [
        "ns",
        "ns~derived",
        "other",
        "other~derived",
        "team-a",
        "team-a~derived",
    ]


def test_the_reads_that_serve_a_precedent_compare_the_hashed_rows_alone() -> None:
    """A stored row that lists two rows of its window and, under `named`, a ranked row
    of the namespace `b` its window leaves out: the read after retrieval matches the two
    fresh pairs, the read before retrieval takes the row, and the namespaces whose marks
    it reads name no `b`. Fails when a named pair is read among the hashes: the window
    then reads as changed."""
    stored = Evidence.from_columns(["b", "ns", "ns"], ["m4", "m1", "m2"], ["named", H1, H2])
    prec = _fast_prec(evidence=stored)
    now = datetime(2026, 9, 12, 8, 30, tzinfo=UTC)
    fresh = [("ns", "m1"), ("ns", "m2")]
    assert pure.validity(prec, _ev(m1=H1, m2=H2), window=fresh) == ""
    assert pure.fast_eligibility(prec, now=now) == ""
    assert pure.fast_namespaces(prec, "ns") == ["ns", "ns~derived"]


def test_marks_block_when_any_plane_moved_at_or_after_the_retrieval() -> None:
    p = _fast_prec()
    at = p.retrieved_at
    assert at is not None
    before, after = at - timedelta(seconds=1), at + timedelta(seconds=1)
    assert pure.marks_block(p, {}, namespaces=["ns"]) == ""
    assert pure.marks_block(p, {"ns": before}, namespaces=["ns"]) == ""
    assert pure.marks_block(p, {"ns": after}, namespaces=["ns"]) == "moved:ns"
    assert (
        pure.marks_block(p, {"ns": at}, namespaces=["ns"]) == "moved:ns"
    )  # same instant: not proven
    assert pure.marks_block(p, {"*": after}, namespaces=["ns"]) == "moved:*"  # an erasure bump
    assert (
        pure.marks_block(p, {"ns": before}, namespaces=["ns"], blacklist_at=after)
        == "moved:blacklist"
    )
    assert pure.marks_block(p, {"ns": before}, namespaces=["ns"], blacklist_at=before) == ""


def test_store_and_lookup_carry_the_retrieval_time() -> None:
    ch = _StubCH(one=None)
    at = datetime(2026, 9, 12, 8, 0, 0, 250000, tzinfo=UTC)
    asyncio.run(
        repo.store(
            org="o",
            namespace="ns",
            precedent_key="k" * 64,
            question="q",
            shape_sha256="",
            answer="Blue [m1].",
            cited_keys=["m1"],
            evidence=_ev(m1=H1),
            retrieved_at=at,
            ch=ch,
        )
    )
    assert ch.inserts[0][1][0]["retrieved_at"] == datetime(2026, 9, 12, 8, 0, 0, 250000)
    stored = {
        "precedent_key": "k" * 64,
        "question": "q",
        "answer": "Blue [m1].",
        "cited_keys": ["m1"],
        "window_namespaces": ["ns"],
        "window_keys": ["m1"],
        "window_sha256": [H1],
        "synth_model": "",
        "reuse_count": 0,
        "created_at": datetime(2026, 9, 12, 8, 0),
        "retrieved_at": datetime(2026, 9, 12, 8, 0, 0, 250000),
    }
    p = asyncio.run(repo.lookup("o", "ns", "k" * 64, ch=_StubCH(one=stored)))
    assert p is not None and p.retrieved_at == at
    touched = _StubCH(one=None)
    asyncio.run(repo.touch(org="o", namespace="ns", prec=p, ch=touched))
    assert touched.inserts[0][1][0]["retrieved_at"] == datetime(2026, 9, 12, 8, 0, 0, 250000)


def test_evidence_for_reads_a_shadow_row_under_its_targets_scope() -> None:
    """A shadow's pair is read under its target's scope, whose term admits only the label
    sets the request holds there; the shadow is never a target of its own, whose plain
    filter would read every row of it."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope

    asked: list[tuple[str, ...] | None] = []

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append(targets)
        return LabelScope(targets=targets, shadows={"ns~derived": (7,)}, org=org)

    label_scope.install(loader)
    ch = _StubCH(
        rows=[
            {"namespace": "ns", "memory_key": "m1", "content_sha256": H1},
            {"namespace": "ns~derived", "memory_key": "r1", "content_sha256": H2},
            {"namespace": "ns", "memory_key": "r1", "content_sha256": "c" * 64},  # not asked
        ]
    )
    ev = asyncio.run(repo.evidence_for("o", [("ns", "m1"), ("ns~derived", "r1")], ch=ch))
    assert ev.hashes == {("ns", "m1"): H1, ("ns~derived", "r1"): H2}
    assert asked == [("ns",)]
    assert "label_set_id" in ch.queries[0][0]


def test_evidence_read_treats_a_redacted_row_as_gone() -> None:
    ch = _StubCH(rows=[])
    asyncio.run(repo.evidence_for("o", [("ns", "m1")], ch=ch))
    assert "redacted_at IS NULL" in ch.queries[0][0]


@pytest.fixture
def fast_env(prec_env, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """prec_env plus the write marks: `marks` is namespace → last write,
    `mark_reads` the namespaces each read of them asked for, `blacklist_at` the
    blacklist watermark, `searches` counts retrievals."""
    import server.memory.app.search as hsearch
    from server.core import namespace_write_marks as marks_repo
    from tests.unit.test_memory_ask import _search_output

    env = prec_env
    env.marks: dict[str, datetime] = {}
    env.mark_reads: list[list[str]] = []
    env.blacklist_at: datetime | None = None
    env.searches = 0

    async def counting_search(search_input: Any):
        env.searches += 1
        return _search_output(list(env.hits))

    async def fake_last_writes(org: str, namespaces: list[str], *, ch: Any = None):
        env.mark_reads.append(list(namespaces))
        return {ns: ts for ns, ts in env.marks.items() if ns in {*namespaces, "*"}}

    async def fake_blacklist(*, ch: Any = None):
        return env.blacklist_at

    monkeypatch.setattr(hsearch, "handle_memory_search", counting_search)
    monkeypatch.setattr(marks_repo, "last_writes", fake_last_writes)
    monkeypatch.setattr(marks_repo, "blacklist_updated_at", fake_blacklist)
    return env


@pytest.mark.asyncio
async def test_an_unmoved_namespace_serves_the_precedent_without_retrieving(fast_env) -> None:
    first = await _ask()
    assert first.source == "synthesized" and fast_env.searches == 1
    row = fast_env.inserts[0]
    assert isinstance(row["retrieved_at"], datetime)

    second = await _ask(query="What is my favorite color?")
    assert second.source == "precedent"
    assert second.answer == first.answer and second.memory_keys == ["m1"]
    assert second.route_reason == "precedent:unmoved:reused=1"
    assert second.results == []
    assert fast_env.searches == 1  # no second retrieval
    assert len(fast_env.llm.calls) == 1
    assert fast_env.inserts[-1]["reuse_count"] == 1


@pytest.mark.asyncio
async def test_the_read_before_retrieval_reads_the_hashed_rows_of_a_precedent_alone(
    fast_env, settings_override, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four ranked rows and a window of two, the fourth row stored in `b`, for an ask that
    reads `ns` and `b`: the precedent lists the third and the fourth under `named`, and
    the same ask, sent again, is served before retrieval. Both reads of the rows, the
    store's and the one before retrieval, ask for the keys `m1` and `m2` alone, and the
    read of the last writes for the namespaces the key reads and their shadows. Fails
    when the read before retrieval reads a row listed under `named` again."""
    from tests.unit.test_memory_ask import _hit

    fast_env.hits += [
        _hit("m3", excerpt="painted the hallway teal"),
        _stored_in(_hit("m4", excerpt="repainted the door"), "b"),
    ]
    settings_override(memory_ask_context_memories=2, memory_ask_recency_weight=0.0)
    _fan_out(monkeypatch, "ns", "b")
    first = await _ask(namespace_scope="all_mine")
    assert first.source == "synthesized" and fast_env.searches == 1
    stored = fast_env.inserts[0]
    assert (stored["window_namespaces"], stored["window_keys"], stored["window_sha256"]) == (
        ["b", "ns", "ns", "ns"],
        ["m4", "m1", "m2", "m3"],
        [pure.NAMED, H1, H2, pure.NAMED],
    )
    second = await _ask(namespace_scope="all_mine")
    assert second.route_reason == "precedent:unmoved:reused=1"
    assert fast_env.searches == 1 and len(fast_env.llm.calls) == 1
    assert fast_env.evidence_reads == [["m1", "m2"], ["m1", "m2"]]
    assert fast_env.mark_reads == [["b", "b~derived", "ns", "ns~derived"]]
    reused = fast_env.inserts[-1]
    assert reused["reuse_count"] == 1
    for column in ("window_namespaces", "window_keys", "window_sha256"):
        assert reused[column] == stored[column]


@pytest.mark.asyncio
async def test_a_write_since_the_retrieval_falls_back_to_the_retrieving_check(fast_env) -> None:
    await _ask()
    fast_env.marks["ns"] = first_at = fast_env.inserts[0]["retrieved_at"].replace(tzinfo=UTC)
    second = await _ask()
    # The mark is at the retrieval instant: not proven unmoved, so retrieval
    # runs; the window is byte-identical, so the precedent still serves the row.
    assert fast_env.searches == 2
    assert second.source == "precedent" and second.route_reason == "precedent:reused=1"
    fast_env.marks["ns"] = first_at - timedelta(seconds=5)
    third = await _ask()
    assert fast_env.searches == 2 and third.route_reason == "precedent:unmoved:reused=2"


@pytest.mark.asyncio
async def test_an_org_wide_erasure_mark_or_a_blacklist_change_blocks_the_fast_path(
    fast_env,
) -> None:
    await _ask()
    at = fast_env.inserts[0]["retrieved_at"].replace(tzinfo=UTC)
    fast_env.marks["*"] = at + timedelta(seconds=1)
    await _ask()
    assert fast_env.searches == 2
    del fast_env.marks["*"]
    fast_env.blacklist_at = at + timedelta(seconds=1)
    await _ask()
    assert fast_env.searches == 3
    fast_env.blacklist_at = at - timedelta(seconds=1)
    await _ask()
    assert fast_env.searches == 3


@pytest.mark.asyncio
async def test_a_cited_row_that_changed_or_vanished_is_a_fast_miss(fast_env) -> None:
    await _ask()
    fast_env.hashes["m2"] = (
        "c" * 64
    )  # an edit the marks would also see; the row check catches it alone
    out = await _ask()
    assert fast_env.searches == 2 and out.source == "synthesized"
    assert len(fast_env.llm.calls) == 2


@pytest.mark.asyncio
async def test_a_window_row_with_no_live_row_is_a_miss_before_retrieval(fast_env) -> None:
    """A precedent is served before retrieval only while every hashed row it lists has a
    live row. A row of its window has none at the repeat, as after a `memory.delete` of
    it: the ask retrieves, the retrieving check misses too, and the answer is synthesized
    again. Fails when the read before retrieval compares only the pairs its read
    returned."""
    await _ask()
    del fast_env.hashes["m2"]
    out = await _ask()
    assert fast_env.searches == 2 and out.source == "synthesized"
    assert len(fast_env.llm.calls) == 2


@pytest.mark.asyncio
async def test_a_window_row_probation_holds_is_a_fast_miss(fast_env, settings_override) -> None:
    """A precedent whose window holds a key one of whose rows probation now holds (written
    by a build or a run that held out fewer rows) is served neither before retrieval nor
    by the retrieving check while probation is on, so the ask answers afresh; a run with
    probation off, whose precedents are keyed apart, serves its own. Fails when either
    path serves an answer written from a row the pool would hold out."""
    await _ask()
    fast_env.held.add("m2")
    second = await _ask()
    assert fast_env.searches == 2, "the fast path retrieved"
    assert second.source == "synthesized", "the retrieving check misses too"
    settings_override(memory_ask_exclude_unverified_external=False)
    await _ask()
    out = await _ask()
    assert fast_env.searches == 3 and out.source == "precedent"
    assert out.route_reason.startswith("precedent:unmoved")


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", [True, False], ids=["hold_on", "hold_off"])
@pytest.mark.parametrize("marked", [False, True], ids=["unmoved", "write_mark"])
async def test_an_ask_that_shows_source_passages_keeps_no_precedent(
    fast_env, settings_override, monkeypatch: pytest.MonkeyPatch, hold: bool, marked: bool
) -> None:
    """An ask that shows source passages (`bodies: "source"`) neither serves a stored
    answer nor stores one, with the probation hold on or off: a passage is the text of an
    evidence row, which no stored window names. The first ask runs with the passage check
    answering false, so a row is stored under the ask's key; the second is synthesized
    again and leaves that row as it is, with the namespace unmoved (the read before
    retrieval would decide) and with its write mark at the first retrieval (the retrieving
    check would). Fails when such an ask is served a stored answer, before retrieval or
    after it, or stores one."""
    from server.memory.app.ask import pipeline

    settings_override(memory_ask_exclude_unverified_external=hold)
    with monkeypatch.context() as unchecked:
        unchecked.setattr(pipeline, "_shows_source_passages", lambda _input: False)
        await _ask(bodies="source")
    assert len(fast_env.inserts) == 1
    if marked:
        fast_env.marks["ns"] = fast_env.inserts[0]["retrieved_at"].replace(tzinfo=UTC)
    second = await _ask(bodies="source")
    assert second.source == "synthesized"
    assert (fast_env.searches, len(fast_env.llm.calls)) == (2, 2)
    assert len(fast_env.inserts) == 1


@pytest.mark.asyncio
async def test_an_ask_for_an_audience_that_narrows_neither_reuses_nor_stores_a_precedent(
    fast_env,
) -> None:
    """A stored answer names no audience, and one named by the header or by the token is
    no field of the request's shape. An audience that is the person read as narrows
    nothing, so its ask shares the caller's precedent. The namespace stays unmoved, so
    the read before retrieval would decide, and the request's own `precedents: true`
    changes nothing. Fails when an ask for a narrowing audience is served a stored answer,
    before retrieval or after it, or stores one."""
    from server.auth import reach

    group = reach.Reach(org="o", audience=reach.Audience("group", "eng", "group:eng"))
    own = reach.Reach(org="o", person="ana", audience=reach.Audience("user", "ana", "user:ana"))
    with reach.bound(group):
        narrowed = await _ask()
    assert narrowed.source == "synthesized" and fast_env.inserts == []
    alone = await _ask()
    assert alone.source == "synthesized" and len(fast_env.inserts) == 1
    with reach.bound(group):
        again = await _ask(precedents=True)
    assert again.source == "synthesized" and len(fast_env.inserts) == 1
    assert fast_env.searches == 3
    with reach.bound(own):
        served = await _ask()
    assert served.route_reason == "precedent:unmoved:reused=1" and fast_env.searches == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("hold", [True, False], ids=["hold_on", "hold_off"])
async def test_two_asks_that_show_source_passages_are_both_synthesized_and_store_nothing(
    fast_env, settings_override, hold: bool
) -> None:
    """Two identical asks that show source passages (`bodies: "source"`) each retrieve and
    each make their LLM call, and neither stores a precedent, with the probation hold on
    or off. Fails when the second is served a stored answer or either ask stores one."""
    settings_override(memory_ask_exclude_unverified_external=hold)
    first = await _ask(bodies="source")
    second = await _ask(bodies="source")
    assert first.source == "synthesized" and second.source == "synthesized"
    assert (fast_env.searches, len(fast_env.llm.calls)) == (2, 2)
    assert fast_env.inserts == []


@pytest.mark.asyncio
async def test_two_asks_that_send_recent_turns_are_both_synthesized_and_store_nothing(
    fast_env,
) -> None:
    """Two identical asks that send the same recent turns (`recent_messages`) each
    retrieve and each make their LLM call, and neither stores a precedent: the turns are
    part of the ask's key and of no stored window, so a delete by key would not find an
    answer written from them. Fails when the second is served a stored answer or either
    ask stores one."""
    turns = [{"role": "user", "content": "we were talking about the teal room"}]
    first = await _ask(recent_messages=turns)
    second = await _ask(recent_messages=turns)
    assert first.source == "synthesized" and second.source == "synthesized"
    assert (fast_env.searches, len(fast_env.llm.calls)) == (2, 2)
    assert fast_env.inserts == []


def _record_hit(key: str = "ticket/7") -> Any:
    """A typed record's hit, as the record leg serves one its pool keeps."""
    from tests.unit.test_memory_ask import _hit

    hit = _hit(key, excerpt="ticket 7: refund approved")
    hit.source, hit.source_class = "record", "asserted"
    return hit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "fast"),
    [
        (["asserted"], True),
        # A record that stores no class is read as `imported`, which probation keeps.
        ([""], True),
        (["imported"], True),
        (["external"], False),
        # The key names every record at it: one held record holds the key.
        (["asserted", "external"], False),
        # No active record at the key: its evidence cannot be classed.
        (None, False),
    ],
)
async def test_a_typed_record_s_stored_answer_is_served_before_retrieval_only_when_classed_and_kept(
    fast_env, stored: list[str] | None, fast: bool
) -> None:
    """While probation is on, a stored answer whose window holds a typed record is served
    before retrieval only when every active record at that key is read by a class
    probation keeps: a record no attestation covers that names `external`, or a key no
    record can be read at, sends the ask to retrieval, whose pool decides. Fails when the
    answer is served without a read of its records' classes."""
    fast_env.hits.append(_record_hit())
    fast_env.records["ticket/7"] = ["asserted"]
    first = await _ask()
    assert first.source == "synthesized" and fast_env.searches == 1
    assert "#record" in fast_env.inserts[0]["window_namespaces"]
    if stored is None:
        del fast_env.records["ticket/7"]
    else:
        fast_env.records["ticket/7"] = stored
    second = await _ask()
    assert fast_env.record_reads == 1, "one keyed read of the records' classes"
    assert (fast_env.searches == 1) is fast
    assert second.route_reason.startswith("precedent:unmoved") is fast


@pytest.mark.asyncio
async def test_a_record_s_class_is_read_only_under_the_hold_out_and_for_record_evidence(
    fast_env, settings_override
) -> None:
    """The read of the records' classes is made only for a stored answer that holds a
    typed record, and only while probation is on: an answer of memory rows alone, and an
    ask with probation off, are served before retrieval with no such read."""
    await _ask()
    plain = await _ask()
    assert plain.route_reason.startswith("precedent:unmoved") and fast_env.record_reads == 0
    settings_override(memory_ask_exclude_unverified_external=False)
    fast_env.hits.append(_record_hit())
    fast_env.records["ticket/7"] = ["external"]
    await _ask()
    out = await _ask()
    assert out.route_reason.startswith("precedent:unmoved") and fast_env.record_reads == 0


def test_record_evidence_is_kept_only_when_every_key_is_classed_and_none_is_held() -> None:
    prec = _fast_prec(
        evidence=Evidence(
            {("ns", "m1"): H1, ("#record", "ticket/7"): H2, ("#summary", "sess-9"): H1}
        )
    )
    assert pure.record_evidence_keys(prec) == ["ticket/7"]
    assert pure.record_evidence_keys(_fast_prec()) == []
    assert pure.records_block(["ticket/7"], {"ticket/7": ["asserted", "", "mirrored"]}) == ""
    held = pure.records_block(["ticket/7"], {"ticket/7": ["asserted", "external"]})
    assert held == "record_held:ticket/7"
    assert pure.records_block(["ticket/7"], {"other": ["asserted"]}) == "record_unclassed:ticket/7"


def test_record_classes_reads_the_active_records_at_the_keys_under_the_request_s_scope() -> None:
    """One statement over the active records at the evidence keys, each keyed as its hit
    is: by its memory key, or `record:<schema>:<id>` for a record that names none."""
    rid = "00000000-0000-4000-8000-000000000001"
    lone = f"record:ticket:{rid}"
    ch = _StubCH(
        rows=[
            {"evidence_key": "ticket/7", "classes": ["asserted", "external"]},
            {"evidence_key": lone, "classes": [""]},
            {"evidence_key": "unasked", "classes": ["asserted"]},
        ]
    )
    got = asyncio.run(repo.record_classes("o", ["ns"], ["ticket/7", lone, "gone"], ch=ch))
    assert got == {"ticket/7": ["asserted", "external"], lone: [""]}
    sql, params = ch.queries[0]
    assert "FROM loom.memory_records FINAL" in sql and "(namespace = {ls_t0:String})" in sql
    assert "status = 'active'" in sql and "tombstoned_at IS NULL" in sql
    # A record that names no key is read by its schema and id, a prefix of the sort key.
    assert "schema_name IN {schemas:Array(String)} AND record_id IN {ids:Array(UUID)}" in sql
    assert params == {
        "org": "o",
        "ls_t0": "ns",
        "keys": ["", "gone", lone, "ticket/7"],
        "schemas": ["ticket"],
        "ids": [rid],
    }
    assert asyncio.run(repo.record_classes("o", ["ns"], [], ch=ch)) == {}
    assert len(ch.queries) == 1


@needs_clickhouse
async def test_record_classes_answers_the_active_records_of_each_key_in_the_namespace(
    tmp_path: Path,
) -> None:
    """Real SQL: a key answers the class of every active record at it, whatever its
    schema; a record that names no key answers under `record:<schema>:<id>` and only
    when its schema and id are asked; a superseded or tombstoned record and another
    namespace's answer nothing."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory_records"))

    async def write(key: str, source_class: str, **over: Any) -> str:
        rid = str(uuid.uuid4())
        row = {
            "record_id": rid,
            "org": "o",
            "namespace": "team",
            "schema_id": str(uuid.uuid4()),
            "schema_name": "ticket",
            "memory_key": key,
            "record_json": "{}",
            "status": "active",
            "created_at": "2026-06-01 12:00:00",
            "source_class": source_class,
            **over,
        }
        await ch.insert("loom.memory_records", [row])
        return rid

    await write("ticket/7", "asserted")
    await write("ticket/7", "external", schema_name="note")
    await write("ticket/7", "imported", namespace="other")
    await write("ticket/8", "external", status="superseded")
    await write("ticket/9", "external", tombstoned_at="2026-06-02 00:00:00")
    lone = f"record:ticket:{await write('', '')}"
    await write("", "external")  # another record with no key, whose id is not asked
    noted = await write("", "imported", schema_name="note")
    keys = ["ticket/7", "ticket/8", "ticket/9", lone, f"record:ticket:{uuid.uuid4()}"]
    # Two records that name no key, each in its own schema; an id asked under a schema
    # that does not hold it answers nothing.
    keys += [f"record:note:{noted}", f"record:memo:{noted}"]
    got = await repo.record_classes("o", ["team"], keys, ch=ch)
    assert {key: sorted(named) for key, named in got.items()} == {
        "ticket/7": ["asserted", "external"],
        lone: [""],
        f"record:note:{noted}": ["imported"],
    }
    # Keys alone: no record is read by id.
    keyed = await repo.record_classes("o", ["team"], ["ticket/9", "ticket/7"], ch=ch)
    assert {key: sorted(named) for key, named in keyed.items()} == {
        "ticket/7": ["asserted", "external"]
    }


@pytest.mark.asyncio
async def test_the_fast_path_is_off_under_the_postgres_authority(monkeypatch) -> None:
    # Its marks and evidence are ClickHouse's, which can trail a delete the authority
    # holds; the ask retrieves, and the precedent is judged against the checked pool.
    from server.core import pg
    from server.memory.app import precedents

    read: list[Any] = []

    async def _lookup(*a: Any, **_k: Any) -> None:
        read.append(a)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(repo, "lookup", _lookup)
    assert await precedents.fast_reuse("k", org="o", namespace="ns") is None
    assert read == [], "no precedent is read"


@pytest.mark.asyncio
async def test_the_fast_path_is_off_with_precedents_off(fast_env) -> None:
    await _ask()
    out = await _ask(precedents=False)
    assert fast_env.searches == 2 and out.source == "synthesized"


@pytest.mark.asyncio
async def test_user_erasure_bumps_the_org_wide_mark_before_its_first_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import namespace_write_marks as marks_repo
    from server.erasure.app import saga as h

    bumps: list[tuple[str, str, str]] = []

    async def fake_bump(org: str, namespace: str, plane: str, *, ch: Any = None) -> None:
        bumps.append((org, namespace, plane))

    async def stop_here(**kw: Any):
        raise RuntimeError("stop")

    async def no_pin(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(marks_repo, "bump", fake_bump)
    monkeypatch.setattr(h, "_do_step", stop_here)
    monkeypatch.setattr(h, "pin_person_hashes", no_pin)  # no directory to read
    with pytest.raises(RuntimeError):
        await h._saga_user_id("o", "u1", completed=set(), row={})
    assert bumps == [("o", "*", "erasure")]


def test_lookup_decodes_a_fixedstring_key_so_the_touch_fits_the_column() -> None:
    stored = {
        "precedent_key": b"k" * 64,
        "question": "q",
        "answer": "Blue [m1].",
        "cited_keys": ["m1"],
        "window_namespaces": ["ns"],
        "window_keys": ["m1"],
        "window_sha256": [H1],
        "synth_model": "",
        "reuse_count": 3,
        "created_at": datetime(2026, 9, 12, 8, 0),
        "retrieved_at": datetime(2026, 9, 12, 8, 0),
    }
    p = asyncio.run(repo.lookup("o", "ns", "k" * 64, ch=_StubCH(one=stored)))
    assert p is not None and p.precedent_key == "k" * 64 and len(p.precedent_key) == 64
    ch = _StubCH(one=None)
    later = datetime(2026, 9, 12, 9, 0, tzinfo=UTC)
    asyncio.run(repo.touch(org="o", namespace="ns", prec=p, retrieved_at=later, ch=ch))
    row = ch.inserts[0][1][0]
    assert row["precedent_key"] == "k" * 64 and row["reuse_count"] == 4
    assert row["retrieved_at"] == datetime(
        2026, 9, 12, 9, 0
    )  # the proof moved up to this retrieval
    plain = _StubCH(one=None)
    asyncio.run(repo.touch(org="o", namespace="ns", prec=p, ch=plain))
    assert plain.inserts[0][1][0]["retrieved_at"] == datetime(
        2026, 9, 12, 8, 0
    )  # untouched when not given


@pytest.mark.asyncio
async def test_a_retrieving_hit_moves_the_retrieval_time_so_the_next_ask_is_fast(fast_env) -> None:
    await _ask()
    first_at = fast_env.inserts[0]["retrieved_at"].replace(tzinfo=UTC)
    fast_env.marks["ns"] = first_at + timedelta(microseconds=1)  # a write after the first retrieval
    second = await _ask()
    assert fast_env.searches == 2 and second.route_reason == "precedent:reused=1"
    touched = fast_env.inserts[-1]
    assert touched["reuse_count"] == 1
    assert touched["retrieved_at"].replace(tzinfo=UTC) > fast_env.marks["ns"]
    third = await _ask()  # the mark now predates the refreshed retrieval time
    assert fast_env.searches == 2 and third.route_reason == "precedent:unmoved:reused=2"


async def test_an_operational_setting_leaves_the_shape_as_it_was() -> None:
    """A timeout, a wait or retry bound or a cache lifetime changes no stored answer:
    raising one during an incident keeps every stored precedent."""
    from server.settings import Settings
    from tests.unit.test_memory_ask import _input

    base = Settings(_env_file=None)  # type: ignore[call-arg]
    for name, value in (
        ("memory_search_rerank_timeout_s", 30.0),
        ("memory_search_hyde_timeout_s", 30.0),
        ("search_page_ttl_s", 60),
        ("memory_search_embed_bound_s", 9.0),
        ("memory_search_embed_bound_retries", 3),
        ("memory_search_fallback_max_wall_ms", 9000),
    ):
        changed = base.model_copy(update={name: value})
        assert await _shape(_input(), changed) == await _shape(_input(), base), name


async def test_ask_shape_names_the_fanout_an_all_mine_ask_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An `all_mine` ask reads the caller's fan-out: two callers whose fan-outs differ never
    share a precedent, though no label narrows either, and one fan-out read in another
    order is one shape."""
    from server.auth import fanout
    from server.settings import settings
    from tests.unit.test_memory_ask import _input

    caller = {"reads": ("ns", "team-a")}

    async def resolve(org: str, *_a: Any, **_k: Any) -> fanout.Fanout:
        return fanout.Fanout(org=org, namespaces=caller["reads"], cap=10)

    monkeypatch.setattr(fanout, "resolve_fanout", resolve)
    wide = await _shape(_input(namespace_scope="all_mine"), settings)
    caller["reads"] = ("ns",)
    narrow = await _shape(_input(namespace_scope="all_mine"), settings)
    caller["reads"] = ("team-a", "ns")
    assert wide != narrow
    assert wide == await _shape(_input(namespace_scope="all_mine"), settings)


async def test_ask_shape_hashes_the_identity_the_token_pins() -> None:
    """Two tokens pinned to different end users, one body that names nobody: the read runs
    as each pinned user, so the shapes (and the precedent keys) must differ; a namespace
    token still shares one shape across readers."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.settings import settings
    from tests.unit.test_memory_ask import _input

    def _token(pinned: str) -> AuthInfo:
        return AuthInfo(
            subject="sa:bot",
            org="o",
            namespaces=("n",),
            roles=(Role.VIEWER,),
            is_service_account=True,
            read_user_id=pinned,
        )

    try:
        set_current_auth(_token("alice"))
        alice = await _shape(_input(), settings)
        # Under alice's token a body that already names alice hashes as the pinned default does.
        named_alice = await _shape(_input(read_scope="own_user", user_id="alice"), settings)
        set_current_auth(_token("bob"))
        bob = await _shape(_input(), settings)
        set_current_auth(_token(""))
        shared = await _shape(_input(), settings)
    finally:
        set_current_auth(None)
    assert alice != bob
    assert shared == await _shape(_input(), settings)
    assert alice == named_alice
    # With no token the same body is served every bot's rules, and the pinned token
    # (which signs no agent) none, so the two never share a shape.
    assert alice != await _shape(_input(read_scope="own_user", user_id="alice"), settings)


async def test_ask_shape_hashes_the_agent_whose_rules_the_token_is_served() -> None:
    """Two tokens pinned to one end user, signed for different bots, one body under the
    default agent: each is served only its own bot's promoted rules, so the precedent
    keys must differ; a caller with no pin hashes the shape without a rule_agent key."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.memory.app.ask.handler import _ASK_SHAPE_EXCLUDE, _shape_settings
    from server.memory.domain.precedents import precedent_key
    from server.operations.base import Role
    from server.settings import settings
    from tests.unit.test_memory_ask import _input

    def _token(agent: str) -> AuthInfo:
        return AuthInfo(
            subject="sa:bot",
            org="o",
            namespaces=("n",),
            roles=(Role.VIEWER,),
            is_service_account=True,
            read_user_id="alice",
            agent_principal=f"agent:{agent}",
        )

    async def _key() -> str:
        return precedent_key(_input().query, await _shape(_input(), settings))

    unpinned = await _key()
    try:
        set_current_auth(_token("support-bot"))
        support = await _key()
        set_current_auth(_token("sales-bot"))
        sales = await _key()
    finally:
        set_current_auth(None)
    assert support != sales
    # With no pin the shape holds no rule_agent key, so an unpinned caller's precedents
    # stay those of every unpinned caller whose label scopes are plain, as here. That
    # shape, by hand:
    body = _input()
    exclude = set(_ASK_SHAPE_EXCLUDE)
    exclude |= {f for f in ("user_id", "session_id") if getattr(body, f) in (None, "-")}
    shape = body.model_dump(exclude=exclude, exclude_defaults=True)
    if shaped := _shape_settings(settings, True):
        shape["settings"] = shaped
    shape["label_scope"] = {"beside": []}
    shape["held_turns"] = True
    shape["read_no_turn"] = True
    shape["side_reads_in_bounds"] = True
    shape["side_reads_in_every_bound"] = True
    shape["ranked_rows_in_scope"] = True
    canonical = json.dumps(shape, sort_keys=True, default=str, separators=(",", ":"))
    without_pin = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert unpinned == precedent_key(body.query, without_pin)


SHADOW_HASH = "d" * 64
TARGET_HASH = "e" * 64


@pytest.fixture
def two_readers(fast_env, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """fast_env with two readers of `ns`: `holder` reads label set 7 of its derived shadow,
    `other` reads no set there. `rows` are the stored rows each may read; the request's
    reader is `reader`, and `hits` are what its search serves."""
    from server.core import label_scope, request_work
    from server.core.label_scope import LabelScope

    env = fast_env
    env.reader = "holder"
    env.rows = {
        "holder": [("ns", "m1", H1), ("ns~derived", "r1", SHADOW_HASH)],
        "other": [("ns", "m1", H1)],
    }

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        found = LabelScope(targets=targets)
        if env.reader == "holder":
            found = LabelScope(targets=targets, shadows={"ns~derived": (7,)}, org=org)
        # Noted on the running read, as the platform's loader notes them.
        request_work.note_admitted(found.shadows, label_scope.sql_admitted(found))
        return found

    async def no_retired_rows(*_a: Any, **_k: Any) -> list[Any]:
        return []

    label_scope.install(loader)
    # A chunk in the window asks for the retired rows behind its facts: there are none.
    monkeypatch.setattr("server.memory.app.ask.pool.superseded_rows_for_pool", no_retired_rows)
    stub = type(repo._default_client())

    class _ReadersCH(stub):  # type: ignore[misc, valid-type]
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            keys = set((params or {}).get("keys", []))
            return [
                {"namespace": ns, "memory_key": k, "content_sha256": h}
                for ns, k, h in env.rows[env.reader]
                if k in keys
            ]

    monkeypatch.setattr(repo, "_default_client", lambda: _ReadersCH())
    return env


def _stored_in(hit: Any, namespace: str) -> Any:
    hit._row_namespace = namespace
    return hit


def _fan_out(monkeypatch: pytest.MonkeyPatch, *namespaces: str) -> None:
    """The caller's fan-out, which an `all_mine` ask reads, is `namespaces`."""
    from server.auth import fanout

    async def resolve(org: str, *_a: Any, **_k: Any) -> fanout.Fanout:
        return fanout.Fanout(org=org, namespaces=namespaces, cap=10)

    monkeypatch.setattr(fanout, "resolve_fanout", resolve)


@pytest.mark.asyncio
async def test_an_answer_read_from_a_labelled_chunk_never_reaches_a_reader_without_its_label(
    two_readers,
) -> None:
    """The holder's window holds a chunk of a labelled row, whose evidence is its excerpt:
    the fast path re-reads no row for it. The other reader asks the same question with
    the same body, and synthesizes from its own window."""
    from server.core import request_work
    from tests.unit.test_memory_ask import _hit

    env = two_readers
    chunk = _hit("chunk:s1:0", excerpt="the launch moves to May")
    chunk.source = "chunk"
    env.hits = [_hit("m1", excerpt="favorite color: blue"), _stored_in(chunk, "ns~derived")]
    first = await _ask()
    assert first.source == "synthesized" and len(env.inserts) == 1

    env.reader, env.hits = "other", [_hit("m1", excerpt="favorite color: blue")]
    out = await _ask()
    assert out.source == "synthesized" and len(env.llm.calls) == 2
    assert env.searches == 2

    env.reader = "holder"
    with request_work.collect_served() as served:
        again = await _ask()
    assert again.source == "precedent" and again.route_reason == "precedent:unmoved:reused=1"
    # Served before any retrieval, the answer noted no row: the run's record takes every
    # set the holder reads in the shadow (`run_reads._record_served`).
    assert served.namespaces == set() and served.admitted == {"ns~derived": {7}}


@pytest.mark.asyncio
async def test_an_answer_read_from_a_labelled_row_never_reaches_a_reader_of_its_key(
    two_readers,
) -> None:
    """The holder's window holds a labelled row whose key a row of the target holds too;
    the other reader's window holds the target's row. A write after the first retrieval
    sends both asks past the fast path, to the check of the window they retrieved."""
    from tests.unit.test_memory_ask import _hit

    env = two_readers
    env.rows["holder"].append(("ns", "r1", TARGET_HASH))
    env.rows["other"].append(("ns", "r1", TARGET_HASH))
    labelled = _stored_in(_hit("r1", excerpt="the launch moves to May"), "ns~derived")
    env.hits = [_hit("m1", excerpt="favorite color: blue"), labelled]
    first = await _ask()
    assert first.source == "synthesized" and len(env.inserts) == 1
    env.marks["ns"] = env.inserts[0]["retrieved_at"].replace(tzinfo=UTC)

    env.reader = "other"
    env.hits = [
        _hit("m1", excerpt="favorite color: blue"),
        _stored_in(_hit("r1", excerpt="the launch is in April"), "ns"),
    ]
    out = await _ask()
    assert out.source == "synthesized" and len(env.llm.calls) == 2
    assert env.searches == 2

    env.reader, env.hits = "holder", [_hit("m1", excerpt="favorite color: blue"), labelled]
    again = await _ask()
    assert again.source == "precedent" and again.route_reason == "precedent:reused=1"


@pytest.mark.asyncio
async def test_an_all_mine_answer_never_reaches_a_caller_who_does_not_read_its_namespaces(
    two_readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One caller's `all_mine` window holds a row of `team-a`, which another caller of `ns`
    does not read: the evidence read checks no grant, so only the key keeps the first
    caller's answer from the second, who synthesizes from its own window."""
    from server.auth import fanout
    from tests.unit.test_memory_ask import _hit

    env = two_readers
    env.reader = "other"
    env.rows["other"].append(("team-a", "t1", TARGET_HASH))
    caller = {"reads": ("ns", "team-a")}

    async def resolve(org: str, *_a: Any, **_k: Any) -> fanout.Fanout:
        return fanout.Fanout(org=org, namespaces=caller["reads"], cap=10)

    monkeypatch.setattr(fanout, "resolve_fanout", resolve)
    elsewhere = _hit("t1", excerpt="the launch moves to May")
    elsewhere.namespace = "team-a"
    env.hits = [_hit("m1", excerpt="favorite color: blue"), elsewhere]
    first = await _ask(namespace_scope="all_mine")
    assert first.source == "synthesized" and len(env.inserts) == 1

    caller["reads"], env.hits = ("ns",), [_hit("m1", excerpt="favorite color: blue")]
    out = await _ask(namespace_scope="all_mine")
    assert out.source == "synthesized" and len(env.llm.calls) == 2
    assert env.searches == 2


@pytest.mark.asyncio
async def test_an_all_mine_answer_read_from_a_labelled_row_keys_each_namespace_s_own_scope(
    two_readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder reads label set 7 of `team-a`'s shadow, the other caller no set; both
    read the same fan-out. The search reads each namespace's scope alone, so the key does
    too: a load of both at once, whose label-set read failed and holds no shadow, would key
    the holder's answer as the other caller's."""
    from server.auth import fanout
    from server.core import label_scope, request_work
    from server.core.label_scope import LabelScope
    from tests.unit.test_memory_ask import _hit

    env = two_readers
    reads: list[tuple[str, ...] | None] = []
    memo: dict[tuple[str, tuple[str, ...] | None], LabelScope] = {}

    async def per_target(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        reads.append(targets)
        found = memo.get((env.reader, targets))
        if found is None:
            shadows = {"team-a~derived": (7,)} if env.reader == "holder" else {}
            if targets != ("team-a",):
                shadows = {}  # the combined load's label-set read failed: no shadow
            found = memo[(env.reader, targets)] = LabelScope(
                targets=targets, shadows=shadows, org=org
            )
        request_work.note_admitted(found.shadows, label_scope.sql_admitted(found))
        return found

    async def resolve(org: str, *_a: Any, **_k: Any) -> fanout.Fanout:
        return fanout.Fanout(org=org, namespaces=("ns", "team-a"), cap=10)

    label_scope.install(per_target)
    monkeypatch.setattr(fanout, "resolve_fanout", resolve)
    chunk = _stored_in(_hit("chunk:s1:0", excerpt="the launch moves to May"), "team-a~derived")
    chunk.source, chunk.namespace = "chunk", "team-a"
    chunk._row_label = (7, (), ())
    env.hits = [_hit("m1", excerpt="favorite color: blue"), chunk]
    first = await _ask(namespace_scope="all_mine")
    assert first.source == "synthesized" and len(env.inserts) == 1
    assert ("ns",) in reads and ("team-a",) in reads

    env.reader, env.hits = "other", [_hit("m1", excerpt="favorite color: blue")]
    out = await _ask(namespace_scope="all_mine")
    assert out.source == "synthesized" and len(env.llm.calls) == 2
    assert env.searches == 2

    env.reader = "holder"
    again = await _ask(namespace_scope="all_mine")
    assert again.source == "precedent" and again.route_reason == "precedent:unmoved:reused=1"


@pytest.mark.asyncio
async def test_a_window_holding_a_labelled_row_the_key_did_not_read_is_not_stored(
    two_readers,
) -> None:
    """The key was hashed from a scope that reads no shadow, and the window holds a chunk of
    a labelled row: no reader of the key is shown to read it, so no answer is stored."""
    from tests.unit.test_memory_ask import _hit

    env = two_readers
    env.reader = "other"
    chunk = _hit("chunk:s1:0", excerpt="the launch moves to May")
    chunk.source = "chunk"
    env.hits = [_hit("m1", excerpt="favorite color: blue"), _stored_in(chunk, "ns~derived")]
    first = await _ask()
    assert first.source == "synthesized" and env.inserts == []
    again = await _ask()
    assert again.source == "synthesized" and len(env.llm.calls) == 2 and env.inserts == []


@pytest.mark.asyncio
async def test_a_label_scope_that_cannot_be_read_fails_the_ask_and_serves_no_precedent(
    two_readers,
) -> None:
    """A grant that cannot be read raises from the scope read the key is hashed from: the
    ask fails, as every other read of the scope fails it, and the stored answer is not
    served."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from tests.unit.test_memory_ask import _hit

    env = two_readers
    env.hits = [_hit("m1", excerpt="favorite color: blue")]
    first = await _ask()
    assert first.source == "synthesized" and len(env.inserts) == 1

    async def unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise RuntimeError("grant unread")

    label_scope.install(unreadable)
    with pytest.raises(RuntimeError, match="grant unread"):
        await _ask()
    assert env.searches == 1 and len(env.llm.calls) == 1
    assert [r["reuse_count"] for r in env.inserts] == [0]


@pytest.mark.asyncio
async def test_a_write_to_a_shadow_or_to_a_namespace_the_key_reads_blocks_the_fast_path(
    fast_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A labelled write lands in its target's derived shadow and marks it there, and an
    `all_mine` ask reads namespaces its window may hold no row of: a mark on any of them
    sends the ask to the retrieving check."""
    from server.auth import fanout

    async def resolve(org: str, *_a: Any, **_k: Any) -> fanout.Fanout:
        return fanout.Fanout(org=org, namespaces=("ns", "team-a"), cap=10)

    monkeypatch.setattr(fanout, "resolve_fanout", resolve)
    first = await _ask(namespace_scope="all_mine")
    assert first.source == "synthesized" and fast_env.searches == 1
    for moved in ("ns~derived", "team-a", "team-a~derived"):
        at = fast_env.inserts[-1]["retrieved_at"].replace(tzinfo=UTC)
        fast_env.marks = {moved: at + timedelta(seconds=1)}
        searches = fast_env.searches
        out = await _ask(namespace_scope="all_mine")
        assert fast_env.searches == searches + 1, moved
        assert out.source == "precedent" and out.route_reason.startswith("precedent:reused=")
    fast_env.marks = {}
    out = await _ask(namespace_scope="all_mine")
    assert out.route_reason.startswith("precedent:unmoved:")


@pytest.mark.asyncio
async def test_a_window_holding_a_row_of_a_namespace_the_key_did_not_read_is_not_stored(
    two_readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key read the fan-out `ns` alone and the search served a row of `team-a`, as a
    change of the live fan-out cap between the two reads would: no reader of the key is
    shown to read it, so no answer is stored."""
    from server.auth import fanout
    from tests.unit.test_memory_ask import _hit

    env = two_readers
    env.reader = "other"
    env.rows["other"].append(("team-a", "t1", TARGET_HASH))

    async def resolve(org: str, *_a: Any, **_k: Any) -> fanout.Fanout:
        return fanout.Fanout(org=org, namespaces=("ns",), cap=10)

    monkeypatch.setattr(fanout, "resolve_fanout", resolve)
    elsewhere = _hit("t1", excerpt="the launch moves to May")
    elsewhere.namespace = "team-a"
    env.hits = [_hit("m1", excerpt="favorite color: blue"), elsewhere]
    first = await _ask(namespace_scope="all_mine")
    assert first.source == "synthesized" and env.inserts == []
