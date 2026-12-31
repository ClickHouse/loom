"""`reads.served_heads_by_ids`, the read `memory.dedup_resolve` finds its pair by, on both
authorities: the heads of ids under a target and its derived shadow that a label scope
admits, each read whole under the name it is stored in.

On ClickHouse the real statements run on clickhouse-local against the production
`loom.memory`. Under Postgres the authority is faked at `pg.fetch`, answering only the
columns a statement names, as the authority does."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope, RequestedRow
from server.memory.store import pg_memory, reads
from server.memory.store.rows import MemoryRow
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

ORG, NS = "acme", "finance"
SHADOW = naming.shadow_of(NS)
READ, HIDDEN = 7, 9  # the shadow's label set the caller reads, and one it does not
REMOVED = "r9#0"  # a removal entry the caller does not hold
SHA = "c" * 64
CANON = "11111111-1111-1111-1111-111111111111"
DUP = "22222222-2222-2222-2222-222222222222"
HIDE = "33333333-3333-3333-3333-333333333333"  # in the shadow, under a set not read
REQ = "44444444-4444-4444-4444-444444444444"  # one only a publication request lets in
REM = "55555555-5555-5555-5555-555555555555"  # in the target, with a removal not held
IDS = [CANON, DUP, HIDE, REQ, REM]

# (memory id, namespace, agent, label set, removals): the pair, and the rows the caller
# may not settle.
_PAIR = [(CANON, NS, "a", 0, ()), (DUP, SHADOW, "b", READ, ())]
_HIDDEN = [
    (HIDE, SHADOW, "c", HIDDEN, ()),
    (REQ, SHADOW, "d", HIDDEN, ()),
    (REM, NS, "e", 0, (REMOVED,)),
]


def _label() -> LabelScope:
    """The caller's scope of the target less its requested versions, as the resolve reads
    it: the target less the removal it does not hold, and of the shadow the set `READ`."""
    asked = (RequestedRow(REQ, HIDDEN, SHA, NS),)
    scope = LabelScope(
        targets=(NS,),
        org=ORG,
        shadows={SHADOW: (READ,)},
        unheld={NS: (REMOVED,)},
        requested={SHADOW: asked},
    )
    return label_scope.without_requested(scope)


@pytest.fixture(autouse=True)
def _scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loader that answers the caller's scope, so a read that loads its own scope reads
    the request's (requested versions included) and not `_label()`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked = (RequestedRow(REQ, HIDDEN, SHA, NS),)
        return LabelScope(
            targets=targets,
            org=org,
            shadows={SHADOW: (READ,)},
            unheld={NS: (REMOVED,)},
            requested={SHADOW: asked},
        )

    monkeypatch.setattr(label_scope, "_loader", load)


def _insert(rows: list[tuple[str, str, str, int, tuple[str, ...]]]) -> list[str]:
    out = []
    for mid, namespace, agent, set_id, removed in rows:
        inputs = "['finance', 'legal']" if naming.is_shadow(namespace) else "[]"
        status, duplicate_of = ("duplicate", CANON) if mid == DUP else ("active", "")
        out.append(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "memory_type, value, memory_id, version, created_at, status, duplicate_of, "
            "content_sha256, label_set_id, input_namespaces, reach_removed) VALUES "
            f"('{ORG}', '{namespace}', '{agent}', 'u', '-', 'k', 'semantic', 'v', '{mid}', 1, "
            f"'2026-01-01 00:00:00', '{status}', '{duplicate_of}', '{SHA}', {set_id}, "
            f"{inputs}, {list(removed)})"
        )
    return out


class _LocalCH:
    """clickhouse-local over `loom.memory` holding `rows`, keeping each statement and its
    parameters."""

    def __init__(self, rows: list[tuple[str, str, str, int, tuple[str, ...]]]) -> None:
        self.setup = [ddl("memory"), *_insert(rows)]
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.statements.append((sql, dict(params or {})))
        return run(self.setup, sql, params)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_clickhouse_serves_the_pair_where_it_is_stored_and_no_hidden_row() -> None:
    """The real statements: the pair stored apart is served, each row under its own name,
    and the rows the scope leaves out (a set not read, a version only a request lets in, a
    removal not held) are absent and change no statement, as where they are not stored.
    Fails when a hidden head is read whole, or when either head statement fails to
    apply the scope it is given."""
    answers = []
    for rows in (_PAIR + _HIDDEN, _PAIR):
        ch = _LocalCH(rows)
        served, repeated = await reads.served_heads_by_ids(
            ORG, NS, IDS, _label(), strong=True, ch=ch
        )  # type: ignore[arg-type]
        assert not repeated
        answers.append(({m: (r.namespace, r.status) for m, r in served.items()}, ch.statements))
    (served, statements), absent = answers
    assert served == {CANON: (NS, "active"), DUP: (SHADOW, "duplicate")}
    assert (served, statements) == absent
    # The two scoped counts bracket the locate and full read under each stored name.
    assert len(statements) == 6
    assert statements[0] == statements[-1]


def _pg_head(row: tuple[str, str, str, int, tuple[str, ...]]) -> dict[str, Any]:
    mid, namespace, _, set_id, removed = row
    return {
        "namespace": namespace,
        "memory_id": mid,
        "deleted_at": None,
        "head_status": "duplicate" if mid == DUP else "active",
        "redacted": False,
        "label_set_id": set_id,
        "reach_removed": list(removed),
        "input_namespaces": ["finance", "legal"] if naming.is_shadow(namespace) else [],
    }


def _whole(row: tuple[str, str, str, int, tuple[str, ...]]) -> MemoryRow:
    mid, namespace, agent, set_id, removed = row
    return MemoryRow(
        memory_id=mid,
        org=ORG,
        namespace=namespace,
        agent=agent,
        user_id="u",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="v",
        content_sha256=SHA,
        confidence=0.8,
        version=1,
        pinned=False,
        created_at="2026-01-01T00:00:00",  # type: ignore[arg-type]
        expires_at=None,
        status="duplicate" if mid == DUP else "active",
        duplicate_of=CANON if mid == DUP else "",
        label_set_id=set_id,
        reach_removed=list(removed),
        input_namespaces=["finance", "legal"] if naming.is_shadow(namespace) else [],
    )


@pytest.mark.asyncio
async def test_postgres_serves_a_pair_stored_in_the_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the heads the authority answers are judged again by label columns its
    head statement does not select: a shadow head arrives with no label set, so the pair
    the list names answers as missing under Postgres alone. The authority keeps what the
    bound condition keeps (a target's row, a shadow's row of a bound set) and answers the
    columns the statement selects."""
    stored = _PAIR + _HIDDEN
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        calls.append((sql, args))
        sets = {v for a in args if isinstance(a, list) for v in a if isinstance(v, int)}
        kept = [
            r
            for r in stored
            if (r[1] == NS and REMOVED not in r[4]) or (r[1] == SHADOW and r[3] in sets)
        ]
        selected = sql.split(" FROM ", 1)[0]  # the columns, not the condition's terms
        return [
            {c: v for c, v in _pg_head(r).items() if re.search(rf"\b{c}\b", selected)} for r in kept
        ]

    async def heads_by_ids(
        org: str, namespace: str, ids: list[str], *, shared: bool = False
    ) -> dict[str, Any]:
        # No head here is a person's kept version, so `shared` leaves none out.
        return {r[0]: _whole(r).model_dump() for r in stored if r[1] == namespace and r[0] in ids}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_memory, "heads_by_ids", heads_by_ids)
    served, repeated = await reads.served_heads_by_ids(ORG, NS, IDS, _label(), strong=True)
    assert not repeated
    assert {m: r.namespace for m, r in served.items()} == {CANON: NS, DUP: SHADOW}
    assert len(calls) == 2 and calls[0] == calls[1]
    _sql, args = calls[0]
    # The scope it was given is the one bound: the set read, and no requested version.
    assert [READ] in args and not any(isinstance(a, list) and HIDDEN in a for a in args)
