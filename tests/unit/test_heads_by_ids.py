"""Heads read by id in one batch (`reads.heads_by_ids`, `own_heads_by_ids`,
`settling_heads_by_ids`): the two statements a batch of ids costs on ClickHouse, the heads each
answers, and the write paths that read through it
(`lifecycle.write_versions_by_ids`, `conflicts.mark_peers_conflicted`,
`conflicts.mark_judged_write`)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.ch_params import chunks
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import conflicts
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import lifecycle, pg_memory, reads
from server.settings import settings
from tests.unit.memory_store import heads_from, sort_key

_COLUMNS = ("namespace", "agent", "user_id", "session_id", "memory_key")
_LOCATE = "SELECT DISTINCT namespace, agent, user_id, session_id, memory_key"
# The two names terms a locating read takes: a write's namespace alone, and a served read's
# names under its label scope (`label_scope.key_sql`).
_WRITE_NAMES = "AND org = {org:String} AND namespace = {ns:String}"
_READ_NAMES = "AND org = {org:String} AND namespace IN {lk_n:Array(String)}"


def _row(mid: str, key: str, version: int, **over: Any) -> dict[str, Any]:
    return {
        "memory_id": mid,
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": key,
        "confidence": 1.0,
        "version": version,
        "pinned": False,
        "created_at": datetime(2026, 1, 1),
        "status": "active",
        "conflict_with": [],
        "tombstoned_at": None,
        **over,
    }


class _Memory:
    """loom.memory's versions. Answers the locating read and the read of heads by key
    under FINAL (the later insert wins a version tie, and tombstoned heads are dropped
    only when the statement asks); a point read by id finds nothing. Records every
    statement. A locating read not scoped to the org and its names fails; one that takes
    a scope's sets of the shadow (`label_scope.namespaces_sql`) locates no other set's row
    there, and of the sets its own-row term reads, only the rows of the writer it binds."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.statements: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.statements.append(sql)
        p = params or {}
        self.params.append(p)
        if _LOCATE in sql:
            if _WRITE_NAMES in sql:
                names = {p["ns"]}
            else:
                assert _READ_NAMES in sql, "unscoped"
                names = set(p["lk_n"])
            ids = set(p["ids"])
            sets = p["ls_l0"] if "label_set_id IN {ls_l0:Array(UInt64)}" in sql else None
            own = p["ls_l0_k"] if "label_set_id IN {ls_l0_k:Array(UInt64)}" in sql else None
            # The writer filters the own sets' rows only where the term names it.
            writer = "label_set_id IN {ls_l0_k:Array(UInt64)} AND actor = {ls_o:String}" in sql

            def in_term(r: dict[str, Any]) -> bool:
                if (sets is None and own is None) or r["namespace"] != p["ls_s0"]:
                    return True
                label = r.get("label_set_id", 0)
                mine = own is not None and label in own
                mine = mine and (not writer or r.get("actor") == p["ls_o"])
                return (sets is not None and label in sets) or mine

            located = {
                tuple(r[c] for c in _COLUMNS)
                for r in self.rows
                if r["memory_id"] in ids
                and r["org"] == p["org"]
                and r["namespace"] in names
                and in_term(r)
            }
            return [dict(zip(_COLUMNS, t, strict=True)) for t in sorted(located)]
        if "FROM loom.memory FINAL" in sql and "keys" in p:
            keys = {tuple(k) for k in p["keys"]}
            heads: dict[Any, dict[str, Any]] = {}
            for r in self.rows:
                k = sort_key(r)
                if k in keys and (k not in heads or r["version"] >= heads[k]["version"]):
                    heads[k] = r
            live = "tombstoned_at IS NULL" in sql
            return [h for h in heads.values() if not live or h["tombstoned_at"] is None]
        raise AssertionError(f"unexpected read: {sql}")

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.statements.append(sql)
        return None


def _ids(n: int) -> list[str]:
    """Ordered ids with hex letters in them, so an upper-case spelling differs."""
    return [f"{i + 1:08x}-aaaa-4aaa-8aaa-aaaaaaaaaaaa" for i in range(n)]


@pytest.fixture(autouse=True)
def _clickhouse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.core.pg.enabled", lambda: False)
    monkeypatch.setattr(settings, "ch_read_your_writes", True)


async def test_a_batch_of_ids_is_two_statements_answered_by_the_id_given() -> None:
    ids = _ids(6)
    replaced, deleted = ids[4], ids[5]
    ch = _Memory(
        [
            *(_row(mid, f"k{i}", 1) for i, mid in enumerate(ids)),
            _row(ids[0], "k0", 3),  # the newer version is the head
            _row(str(uuid.uuid4()), "k4", 2),  # another id took the key over
            _row(deleted, "k5", 2, tombstoned_at=datetime(2026, 1, 2)),
            _row(ids[1], "k1", 9, namespace="other"),  # another namespace's row
        ]
    )
    asked = [ids[0].upper(), ids[0], ids[1], ids[1], ids[2], "x", ids[3], replaced, deleted]
    heads = await reads.heads_by_ids("o", "n", asked, ch=ch, strong=True)
    assert len(ch.statements) == 2
    assert all("select_sequential_consistency = 1" in sql for sql in ch.statements)
    assert {mid: (h.memory_key, h.version) for mid, h in heads.items()} == {
        ids[0].upper(): ("k0", 3),
        ids[0]: ("k0", 3),
        ids[1]: ("k1", 1),
        ids[2]: ("k2", 1),
        ids[3]: ("k3", 1),
    }


@pytest.mark.parametrize("newer_first", [True, False])
async def test_an_id_under_two_keys_answers_its_newer_head(newer_first: bool) -> None:
    (mid,) = _ids(1)
    rows = [_row(mid, "newer", 4), _row(mid, "older", 2, session_id="s")]
    ch = _Memory(rows if newer_first else rows[::-1])
    heads = await reads.heads_by_ids("o", "n", [mid], ch=ch)
    assert (heads[mid].memory_key, heads[mid].version) == ("newer", 4)
    assert not any("select_sequential_consistency" in sql for sql in ch.statements)


async def test_strong_reads_without_sequential_consistency_when_read_your_writes_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ch_read_your_writes", False)
    (mid,) = _ids(1)
    ch = _Memory([_row(mid, "k", 1)])
    heads = await reads.heads_by_ids("o", "n", [mid], ch=ch, strong=True)
    assert list(heads) == [mid] and len(ch.statements) == 2
    assert not any("select_sequential_consistency" in sql for sql in ch.statements)


async def test_more_ids_than_one_field_holds_are_read_a_slice_at_a_time() -> None:
    ids = _ids(4000)
    ch = _Memory([_row(mid, f"k{i}", 1) for i, mid in enumerate(ids)])
    heads = await reads.heads_by_ids("o", "n", ids, ch=ch)
    assert sorted(heads) == ids
    assert len(ch.statements) > 2
    for p in ch.params:
        bound = p["ids"] if "ids" in p else p["keys"]
        assert len(list(chunks(bound))) == 1


async def test_heads_from_reads_each_id_alone_over_the_whole_namespace() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    (mid, missing) = _ids(2)

    async def get_by_id(memory_id: str, **kw: Any) -> str | None:
        calls.append((memory_id, kw))
        return "head" if memory_id == mid else None

    heads = await heads_from(get_by_id)("o", "n", [mid, missing], ch="ch", strong=True)
    assert heads == {mid: "head"}
    want = {"org": "o", "namespace": "n", "ch": "ch", "scope": WHOLE_NAMESPACE, "strong": True}
    assert calls == [(mid, want), (missing, want)]


async def test_no_uuid_to_read_sends_no_statement() -> None:
    ch = _Memory([])
    assert await reads.heads_by_ids("o", "n", ["", "x"], ch=ch, strong=True) == {}
    assert ch.statements == []


async def test_ids_that_locate_no_key_send_only_the_locating_read() -> None:
    ch = _Memory([])
    assert await reads.heads_by_ids("o", "n", _ids(3), ch=ch) == {}
    assert len(ch.statements) == 1


SHADOW = shadow_of("n")


def _reading_shadow(monkeypatch: pytest.MonkeyPatch, *sets: int) -> None:
    """The request's label scope reads `sets` of each target's derived shadow."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow_of(t): sets for t in targets or ()})

    monkeypatch.setattr(label_scope, "_loader", load)


async def test_an_id_stored_in_the_shadow_the_scope_reads_answers_its_head_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read by id finds a head in the namespace alone, so a memory a labelled
    write stored in the derived shadow reads as absent to a request that reads it, or when
    it serves a head of the shadow whose label set the request does not read. A write's read
    finds neither."""
    _reading_shadow(monkeypatch, 7)
    shown, hidden, kept = _ids(3)
    ch = _Memory(
        [
            _row(shown, "k0", 2, namespace=SHADOW, label_set_id=7),
            _row(shown, "k0", 1, tombstoned_at=datetime(2026, 1, 2)),  # the version it replaced
            _row(hidden, "k1", 1, namespace=SHADOW, label_set_id=8),
            _row(kept, "k2", 1),
        ]
    )
    heads = await reads.heads_by_ids("o", "n", [shown, hidden, kept], ch=ch)
    assert {mid: (h.namespace, h.version) for mid, h in heads.items()} == {
        shown: (SHADOW, 2),
        kept: ("n", 1),
    }
    assert ch.params[0]["lk_n"] == ["n", SHADOW]
    written = await reads.heads_by_ids_for_write("o", "n", [shown, hidden, kept], ch=ch)
    assert list(written) == [kept]


def _reading_own_rows(monkeypatch: pytest.MonkeyPatch, **over: Any) -> None:
    """The request's label scope reads set 13 of each target's derived shadow on the rows
    `sa:me` wrote alone (`LabelScope.own_only`), with `over`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        own_only = {shadow_of(t): frozenset({13}) for t in targets or ()}
        return LabelScope(targets=targets, org="o", own_only=own_only, own_actor="sa:me", **over)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.mark.parametrize(
    ("sets", "own_rows"),
    [((7,), False), ((), False), ((), True)],
    ids=["unread-set", "unread-shadow", "another-writers-own-rows-set"],
)
async def test_a_hidden_head_of_the_shadow_reads_as_an_absent_id(
    monkeypatch: pytest.MonkeyPatch, sets: tuple[int, ...], own_rows: bool
) -> None:
    """A head of the shadow whose set the request does not read, of a shadow it reads no
    set of, or another writer's head of a set the request reads on its own rows alone,
    answers as an absent id, through the very statements an absent id sends. Fails when
    the locating read finds the key of a head the scope's sets or its own-row term leave
    out, which then costs the read of heads under FINAL that an absent id never sends."""
    (hidden,) = _ids(1)
    if own_rows:
        _reading_own_rows(monkeypatch)
        row = _row(hidden, "k", 1, namespace=SHADOW, label_set_id=13, actor="sa:other")
    else:
        _reading_shadow(monkeypatch, *sets)
        row = _row(hidden, "k", 1, namespace=SHADOW, label_set_id=8)
    ch, absent = _Memory([row]), _Memory([])
    assert await reads.heads_by_ids("o", "n", [hidden], ch=ch) == {}
    assert await reads.heads_by_ids("o", "n", [hidden], ch=absent) == {}
    assert (ch.statements, ch.params) == (absent.statements, absent.params)


async def test_the_reader_s_own_head_of_a_set_read_on_their_own_rows_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The request reads the shadow's set 13 on the reader's own rows alone
    (`LabelScope.own_only`) and holds an open publication request for a version of set 9:
    the reader's own head of set 13 is served, while another writer's head of that set and
    the requested version are not, as the review queue lists neither. Fails when the read
    names no table, which names no shadow and answers the reader's own head as an absent
    id, or when it lets in the requested version."""
    mine, theirs, asked = _ids(3)
    sha = "a" * 64
    _reading_own_rows(
        monkeypatch, requested={SHADOW: (label_scope.RequestedRow(asked, 9, sha, "n"),)}
    )
    ch = _Memory(
        [
            _row(mine, "k0", 1, namespace=SHADOW, label_set_id=13, actor="sa:me"),
            _row(theirs, "k1", 1, namespace=SHADOW, label_set_id=13, actor="sa:other"),
            _row(asked, "k2", 1, namespace=SHADOW, label_set_id=9, content_sha256=sha),
        ]
    )
    heads = await reads.heads_by_ids("o", "n", [mine, theirs, asked], ch=ch)
    assert {mid: h.namespace for mid, h in heads.items()} == {mine: SHADOW}
    assert ch.params[0]["lk_n"] == ["n", SHADOW] and ch.params[0]["ls_o"] == "sa:me"
    assert "actor = {ls_o:String}" in ch.statements[0]


async def test_own_heads_read_no_shadow_and_shared_heads_keep_each_names_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `own_heads_by_ids` names a derived shadow the request reads, so a report or
    a mark reads and notes shadow rows it acts on none of; or when `settling_heads_by_ids`
    keeps one head an id holds under the namespace's two names, leaves out one the
    request's label scope hides, or returns a person's kept version, which keeps the
    memory's id beside the shared one: a change request is settled by the newest shared
    head whoever may read it, and its card shows the newest shared head the caller reads."""
    _reading_shadow(monkeypatch, 7)
    both, hidden, plain = _ids(3)
    kept_entry = label_scope.kept_entry("ann@acme.com")
    rows = [
        _row(both, "k0", 3, namespace=SHADOW, label_set_id=7),
        _row(both, "k0", 2),  # a labelled write that left the namespace's version live
        _row(
            both,
            "k0",
            4,
            namespace=SHADOW,
            user_id="ann@acme.com",
            label_set_id=7,
            input_namespaces=["n", kept_entry],
        ),
        _row(hidden, "k1", 1, namespace=SHADOW, label_set_id=8),
        _row(plain, "k2", 1),
    ]
    own = _Memory(rows)
    heads = await reads.own_heads_by_ids("o", "n", [both, hidden, plain], ch=own)
    assert {mid: (h.namespace, h.version) for mid, h in heads.items()} == {
        both: ("n", 2),
        plain: ("n", 1),
    }
    assert [p["lk_n"] for p in own.params if "lk_n" in p] == [["n"]]
    shared = _Memory(rows)
    found = await reads.settling_heads_by_ids("o", "n", [both, hidden, plain], ch=shared)
    assert {mid: [(h.namespace, h.version) for h in hs] for mid, hs in found.items()} == {
        both: [(SHADOW, 3), ("n", 2)],
        hidden: [(SHADOW, 1)],
        plain: [("n", 1)],
    }
    assert [p["lk_n"] for p in shared.params if "lk_n" in p] == [["n", SHADOW]]
    # A read that serves the person's heads serves them their newer kept version.
    served = await reads.heads_by_ids("o", "n", [both], ch=_Memory(rows))
    assert (served[both].namespace, served[both].version) == (SHADOW, 4)


async def test_a_writes_read_of_the_shared_head_leaves_out_a_kept_version() -> None:
    """A person's kept version of a memory stored in the derived shadow keeps its id beside
    the shared version there, under the person's user_id. Fails when a write's read of the
    shared head (`heads_by_ids_for_write` with `shared`) picks the kept version as the
    newer, so a review's status or attestation would land on the person's own version, or
    when it reads under any name but the one it is given."""
    (mid,) = _ids(1)
    rows = [
        _row(mid, "k0", 2, namespace=SHADOW, label_set_id=7),
        _row(
            mid,
            "k0",
            3,
            namespace=SHADOW,
            user_id="ann@acme.com",
            label_set_id=7,
            input_namespaces=[label_scope.kept_entry("ann@acme.com")],
        ),
    ]
    ch = _Memory(rows)
    shared = await reads.heads_by_ids_for_write("o", SHADOW, [mid], ch=ch, shared=True)
    assert (shared[mid].user_id, shared[mid].version) == ("-", 2)
    assert [p["ns"] for p in ch.params if "ns" in p] == [SHADOW]
    newest = await reads.heads_by_ids_for_write("o", SHADOW, [mid], ch=_Memory(rows))
    assert (newest[mid].user_id, newest[mid].version) == ("ann@acme.com", 3)


async def test_writing_versions_of_ten_rows_reads_them_in_two_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = _ids(10)
    ch = _Memory([_row(mid, f"k{i}", 1) for i, mid in enumerate(ids)])
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], read: Any, **_: Any) -> int:
        assert [r.memory_id for r in read] == ids
        written.extend(rows)
        return len(rows)

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    n = await lifecycle.write_versions_by_ids(
        "o", ids, lambda row: {"status": "active"}, namespace="n", ch=ch, strong=True
    )
    assert n == 10 and [r["memory_id"] for r in written] == ids
    assert all(r["version"] > 1 for r in written)
    assert len(ch.statements) == 2


@pytest.mark.parametrize(
    ("which", "change"),
    [
        *[
            (which, change)
            for which in ("earlier", "later")
            for change in ("superseded", "redated", "high")
        ],
        ("before", "external"),
        ("before", "definition"),
        ("before", "scoped"),
        ("before", "different_type"),
        ("before", "undecided"),
    ],
)
async def test_an_import_rechecks_both_versions_when_it_gets_the_review_locks(
    monkeypatch: pytest.MonkeyPatch, which: str, change: str
) -> None:
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from server.memory.app import conflict_resolver, value_updates
    from server.memory.domain.decision_schema import PROPOSED_TAG
    from server.memory.store import conflicts as store

    old, new = _ids(2)
    earlier = _row(
        old,
        "earlier",
        10,
        value='"The retry limit is 1."',
        valid_at=datetime(2026, 1, 2),
        content_sha256="first",
        source_class="asserted",
    )
    later = _row(
        new,
        "later",
        10,
        value='"The retry limit is 2."',
        valid_at=datetime(2026, 1, 3),
        content_sha256="second",
        source_class="asserted",
    )
    ch = _Memory([earlier, later])
    if which == "before":
        revision = {**later, "version": 11}
        revision.update(
            {
                "external": {"source_class": "external"},
                "definition": {"memory_type": "definition"},
                "different_type": {"memory_type": "episodic"},
                "scoped": {"tags": ["scope:session"]},
                "undecided": {"tags": [PROPOSED_TAG]},
            }[change]
        )
        ch.rows.append(revision)
    held = []

    @asynccontextmanager
    async def hold(org, namespace, a, b):
        if which == "before":
            yield
            return
        assert (a.version, b.version) == (10, 10)
        changed = {**(earlier if which == "earlier" else later), "version": 11}
        if change == "superseded":
            changed["status"] = "superseded"
        elif change == "redated":
            changed["valid_at"] = datetime(2026, 1, 1 if which == "later" else 4)
        else:
            changed["sensitivity"] = "high"
        ch.rows.append(changed)
        held.append(1)
        yield

    insert = AsyncMock()
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    monkeypatch.setattr(conflict_resolver, "_pair_locks", hold)
    monkeypatch.setattr(store, "allowed_pair", AsyncMock(return_value=None))
    monkeypatch.setattr(
        value_updates, "_peers_codes_first", AsyncMock(return_value=[{**earlier, "cos": 0.92}])
    )
    refused = AsyncMock()
    monkeypatch.setattr(value_updates, "refuse_outranked", refused)
    result = await value_updates.link_value_updates(
        org="o", namespace="n", agent="a", rows=[later], embeddings_by_key={"later": [1.0]}, ch=ch
    )
    if which != "before":
        assert held == [1]
    if change == "external":
        assert refused.await_args.kwargs["kept"]
    insert.assert_not_awaited()
    assert result.errors == 0 and not result.links and not result.follow_links


@pytest.mark.parametrize("guard_index", [0, 1], ids=["winner", "loser"])
@pytest.mark.parametrize("failure", ["missing", "mismatched"])
async def test_reviewed_heads_that_are_stale_or_missing_write_nothing(
    monkeypatch: pytest.MonkeyPatch, guard_index: int, failure: str
) -> None:
    winner, loser = _ids(2)
    ids = [winner, loser]
    rows = [_row(mid, f"k{i}", 1, content_sha256="reviewed") for i, mid in enumerate(ids)]
    if failure == "missing":
        rows.pop(guard_index)
    else:
        rows[guard_index]["content_sha256"] = "changed"
    ch = _Memory(rows)

    async def unexpected_write(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("stale heads must not be written")

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", unexpected_write)
    assert (
        await lifecycle.write_versions_by_ids(
            "o",
            [loser],
            lambda row: {"status": "deleted"},
            namespace="n",
            ch=ch,
            guard_sha256={winner: "reviewed", loser: "reviewed"},
            exact=True,
            whole=True,
        )
        == 0
    )


async def test_reviewed_heads_still_propagate_transient_admission_contention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    winner, loser = _ids(2)
    ch = _Memory(
        [_row(mid, f"k{i}", 1, content_sha256="reviewed") for i, mid in enumerate([winner, loser])]
    )

    async def contended(*args: Any, **kwargs: Any) -> None:
        raise pg_memory.AdmissionContendedError("head changed during admission")

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", contended)
    with pytest.raises(pg_memory.AdmissionContendedError):
        await lifecycle.write_versions_by_ids(
            "o",
            [loser],
            lambda row: {"status": "deleted"},
            namespace="n",
            ch=ch,
            guard_sha256={winner: "reviewed", loser: "reviewed"},
            exact=True,
            whole=True,
        )


@pytest.mark.parametrize("protected_index", [0, 1], ids=["winner", "loser"])
async def test_a_protected_head_prevents_the_whole_settlement_write(
    monkeypatch: pytest.MonkeyPatch, protected_index: int
) -> None:
    winner, loser = _ids(2)
    ids = [winner, loser]
    rows = [_row(mid, f"k{i}", 1, content_sha256="reviewed") for i, mid in enumerate(ids)]
    rows[protected_index]["sensitivity"] = "high"
    ch = _Memory(rows)

    async def unexpected_write(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a protected head must prevent the whole write")

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", unexpected_write)
    assert (
        await lifecycle.write_versions_by_ids(
            "o",
            ids,
            lambda row: {"status": "active"},
            namespace="n",
            ch=ch,
            skip=lambda row: row.sensitivity == "high",
            guard_sha256={winner: "reviewed", loser: "reviewed"},
            exact=True,
            whole=True,
        )
        == 0
    )


@pytest.mark.parametrize("edited", [False, True])
async def test_a_resolver_retirement_guards_the_winner_through_commit(
    monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    from unittest.mock import AsyncMock

    import server.memory.store as memory_repo
    from server.memory.domain import standing
    from server.memory.domain.conflicts import conflict_peer
    from server.memory.store import protection_gate

    winner, loser = _ids(2)
    latest = _row(winner, "later", 10, valid_at=datetime(2026, 1, 3), content_sha256="new")
    ch = _Memory(
        [latest, _row(loser, "earlier", 10, valid_at=datetime(2026, 1, 2), content_sha256="old")]
    )
    heads = await reads.heads_by_ids("o", "n", [winner, loser], ch=ch, strong=True)
    seen = []

    async def standing_read(*args: Any) -> dict[str, float]:
        seen.append(winner)
        if edited:
            ch.rows.append(
                latest | dict(version=11, valid_at=datetime(2026, 1, 1), tags=["scope:session"])
            )
        return {loser: standing.DECIDED}

    commit = AsyncMock(side_effect=pg_memory.AdmissionContendedError("stop at the commit"))
    monkeypatch.setattr(memory_repo, "get_by_id", AsyncMock(return_value=heads[winner]))
    monkeypatch.setattr(conflicts, "_victims_behind", standing_read)
    monkeypatch.setattr(protection_gate, "skipper", AsyncMock(return_value=lambda row: False))
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", commit)
    written = await conflicts.apply_refines(
        org="o",
        namespace="n",
        new_memory_id=winner,
        new_memory_key="later",
        refined_peers=[conflict_peer(heads[loser])],
        ch=ch,
        record_into={},
        expected_sha256="new",
        expected_version=10,
    )
    assert not written and seen == [winner]
    if edited:
        commit.assert_not_awaited()
    else:
        commit.assert_awaited_once()
        guards = commit.await_args.kwargs["guard_heads"]
        assert [(str(h.memory_id), h.version) for h in guards.values()] == [(winner, 10)]


@pytest.mark.parametrize("edited", [0, 1], ids=["target", "peer"])
@pytest.mark.parametrize("linked", [True, False], ids=["clear", "flag"])
async def test_a_resolver_link_write_requires_both_compared_versions(
    monkeypatch: pytest.MonkeyPatch, edited: int, linked: bool
) -> None:
    from server.memory.app import conflict_resolver as resolver

    ids = _ids(2)
    original = [
        _row(
            mid,
            f"k{i}",
            1,
            content_sha256="same text",
            status="conflicted" if linked else "active",
            conflict_with=[ids[1 - i]] if linked else [],
        )
        for i, mid in enumerate(ids)
    ]
    ch = _Memory(original)
    pair = await reads.heads_by_ids("o", "n", ids, ch=ch, strong=True)
    left, right = (pair[mid] for mid in ids)
    # The scope changed after the row locks were checked. The text stayed the same.
    ch.rows.append(original[edited] | {"version": 2, "tags": ["scope:session"]})

    async def unexpected_write(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a stale verdict must change neither side")

    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(lifecycle, "_default_client", lambda: ch)
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", unexpected_write)
    change = resolver._clear if linked else resolver._flag
    assert not await change("o", left, right)


async def test_marking_ten_peers_conflicted_reads_heads_in_six_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    new, *peers = _ids(11)
    ch = _Memory([_row(mid, f"k{i}", 1) for i, mid in enumerate([new, *peers])])
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], read: Any, **_: Any) -> int:
        written.extend(rows)
        return len(rows)

    async def mirrored(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(lifecycle, "_default_client", lambda: ch)
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    monkeypatch.setattr(lifecycle, "_mirror_statuses", mirrored)
    landed = await conflicts.mark_peers_conflicted(
        org="o", namespace="n", new_memory_id=new, peer_ids=peers
    )
    assert landed == "conflict"
    # The peers, read once to judge them and once to write them, and the new row.
    assert len(ch.statements) == 6
    assert [(r["memory_id"], r["status"]) for r in written] == [
        (mid, "conflicted") for mid in [new, *peers]
    ]
    assert written[0]["conflict_with"] == peers
    assert all(r["conflict_with"] == [new] for r in written[1:])


async def test_a_peer_stored_in_the_shadow_is_neither_linked_nor_flagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the peer heads read by id, which include a derived shadow the request
    reads, let a shadow row into the mark: no shadow row is ever flagged, so the new row
    names only the peer stored in the namespace."""
    _reading_shadow(monkeypatch, 7)
    new, peer, labelled = _ids(3)
    ch = _Memory(
        [
            _row(new, "k0", 1),
            _row(peer, "k1", 1),
            _row(labelled, "k2", 1, namespace=SHADOW, label_set_id=7),
        ]
    )
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], read: Any, **_: Any) -> int:
        written.extend(rows)
        return len(rows)

    async def mirrored(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(lifecycle, "_default_client", lambda: ch)
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    monkeypatch.setattr(lifecycle, "_mirror_statuses", mirrored)
    landed = await conflicts.mark_peers_conflicted(
        org="o", namespace="n", new_memory_id=new, peer_ids=[peer, labelled]
    )
    assert landed == "conflict"
    assert [(r["memory_id"], r["conflict_with"]) for r in written] == [
        (new, [peer]),
        (peer, [new]),
    ]
    # The peers are read under the namespace alone: no shadow row is read or noted.
    assert not any(SHADOW in p.get("lk_n", ()) for p in ch.params)


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    ("change", "lands"),
    [
        ({"verified_by": "human:ann"}, True),
        ({"pinned": True}, True),
        ({"value": '{"limit": 6}', "value_json": '{"limit": 6}', "content_sha256": "new"}, False),
        ({"value": REDACTED_VALUE, "value_json": "{}", "redacted_at": datetime(2026, 1, 2)}, False),
    ],
    ids=["verified", "pinned", "edited", "redacted"],
)
async def test_a_later_verdict_lands_while_the_head_holds_the_content_judged(
    monkeypatch: pytest.MonkeyPatch, authority: str, change: dict[str, Any], lands: bool
) -> None:
    """On either authority. The JSON column of ClickHouse renders a whole float as an
    integer, so a verification there stores another hash of the same value; a Postgres head
    is served as its text, whose hash a verification keeps."""
    (mid,) = _ids(1)
    judged = sha256_value({"limit": 5.0})
    text, rendered = '{"limit": 5.0}', '{"limit": 5}'
    verified = "verified_by" in change and authority == "clickhouse"
    head = _row(mid, "k", 7) | {
        "value": text,
        "value_json": rendered if authority == "clickhouse" else text,
        "content_sha256": sha256_value({"limit": 5}) if verified else judged,
        **change,
    }
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], read: Any, **_: Any) -> int:
        written.extend(rows)
        return len(rows)

    async def mirrored(*_: Any, **__: Any) -> None:
        return None

    async def postgres_heads(
        _org: str, _ns: str, ids: list[str], **_: Any
    ) -> dict[str, dict[str, Any]]:
        return {i: head for i in ids}

    monkeypatch.setattr("server.core.pg.enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg_memory, "heads_by_ids", postgres_heads)
    monkeypatch.setattr(lifecycle, "_default_client", lambda: _Memory([head]))
    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    monkeypatch.setattr(lifecycle, "_mirror_statuses", mirrored)
    landed = await conflicts.mark_judged_write(
        org="o",
        namespace="n",
        memory_id=mid,
        expected_sha256=judged,
        update=lambda _row: {"status": "conflicted"},
    )
    assert landed is lands
    assert [(r["status"], r["version"], r["value"]) for r in written] == (
        [("conflicted", 8, text)] if lands else []
    )


async def test_an_id_given_in_two_spellings_is_written_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mid, missing = _ids(2)
    ch = _Memory([_row(mid, "k", 1)])
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], read: Any, **_: Any) -> int:
        written.extend(rows)
        return len(rows)

    monkeypatch.setattr(lifecycle, "insert_versions_over_heads", insert)
    given = [mid.upper(), mid]
    assert (
        await lifecycle.write_versions_by_ids("o", given, lambda row: {}, namespace="n", ch=ch) == 1
    )
    assert [r["memory_id"] for r in written] == [mid]
    written.clear()
    assert (
        await lifecycle.write_versions_by_ids(
            "o", [*given, missing], lambda row: {}, namespace="n", ch=ch, whole=True
        )
        == 0
    )
    assert written == []
