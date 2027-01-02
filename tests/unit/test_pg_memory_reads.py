"""The authority's head reads and the usage fold's counter upsert
(`server.memory.store.pg_memory`): the statement each builds for its filters, every
`$n` bound to an argument, and text Postgres cannot store never sent."""

from __future__ import annotations

import contextlib
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from operator import itemgetter
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.seal import SEALED
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import instructions
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.head_row import TYPED_HEAD_FIELDS
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.sealed_memory import CONTENT_FIELDS
from server.memory.domain.search_types import RowKey
from server.memory.store import pg_memory, reads
from server.memory.store.instructions import RefRow
from server.memory.store.rows import Identity
from tests.unit._pg_selected import selected
from tests.unit.memory_rows import CONTENT_KEY, projection_row, sealed

NUL = "a\x00b"
OWN_SESSION = ReadFilters(scope="own_session", user_id="u", session_id="s")
OWN_USER = ReadFilters(scope="own_user", user_id="u", session_id=None)
_ORG_WIDE = LabelScope(targets=None)


class _PG:
    """Records each statement and answers it with `rows`; with `projects`, each row holds
    only the columns the statement selects (`c.<name>` or `AS <name>`); with `selects`,
    only those of its outer SELECT list, each of which a row must hold (`selected`)."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.status = "INSERT 0 0"
        self.projects = False
        self.selects = False

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if self.selects:
            return selected(sql, self.rows)
        if not self.projects:
            return self.rows
        listed = sql.split("FROM", 1)[0]
        names = set(re.findall(r"\bc\.(\w+)", listed)) | set(re.findall(r"\bAS (\w+)", listed))
        return [{k: v for k, v in row.items() if k in names} for row in self.rows]

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append((sql, args))
        return self.rows[0] if self.rows else None

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return self.status

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return next(iter(self.rows[0].values())) if self.rows else None

    def only(self) -> tuple[str, tuple[Any, ...]]:
        (call,) = self.calls
        sql, args = call
        # Every placeholder names an argument, and every argument is used.
        assert {int(n) for n in re.findall(r"\$(\d+)", sql)} == set(range(1, len(args) + 1))
        return call


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _PG:
    store = _PG()
    monkeypatch.setattr(pg, "fetch", store.fetch)
    monkeypatch.setattr(pg, "fetchrow", store.fetchrow)
    monkeypatch.setattr(pg, "execute", store.execute)
    monkeypatch.setattr(pg, "fetchval", store.fetchval)
    return store


def _head(**over: Any) -> dict[str, Any]:
    row = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", "session_id": "s"}
    return {**row, "memory_key": "k", "memory_id": str(uuid.uuid4()), "version": 1, **over}


def _sealed(**fields: Any) -> dict[str, Any]:
    """The fields of a stored row a statement selects (`sealed_memory.fields_sql`), its
    content sealed."""
    return sealed(fields)


def _record(
    row: dict[str, Any], evidence: Any = None, recall: Any = None, recalled_at: Any = None
) -> dict[str, Any]:
    """A head read's record (`pg_memory._COUNTED_ROW`): the head's typed columns (the row's
    own, else `_head`'s), the stored row sealed with its key, and its counters."""
    typed = {**_head(), **row}
    return {
        **{col: typed.get(col, "") for col in TYPED_HEAD_FIELDS},
        "row": sealed(pg_memory.encode_row(row)),
        "content_key": CONTENT_KEY,
        "folded_evidence": evidence,
        "folded_recall": recall,
        "folded_recalled_at": recalled_at,
    }


@pytest.mark.asyncio
async def test_heads_for_identity_opens_the_wildcard_axes(fake: _PG) -> None:
    fake.rows = [{"memory_key": "k", **_record(_head())}]
    heads = await pg_memory.heads_for_identity(
        ("o", "n", "*", "-", "-"), ["k", NUL], scope=OWN_SESSION, exclude_high_sensitivity=True
    )
    assert list(heads) == ["k"]
    sql, args = fake.only()
    assert args[1] == ["k"]  # a key with a NUL is in no head
    assert args[2] == ["n"] and "(namespace = ANY($3::text[]))" in sql
    assert "agent =" not in sql and "AND user_id = $4 AND session_id = $5" in sql
    assert "IS DISTINCT FROM 'high'" in sql and "tombstoned_at' IS NULL" in sql


@pytest.mark.asyncio
async def test_heads_for_identity_narrows_each_named_axis(fake: _PG) -> None:
    await pg_memory.heads_for_identity(
        ("o", "n", "a", "u", "s"), ["k"], scope=WHOLE_NAMESPACE, retained_only=True
    )
    sql, args = fake.only()
    assert args[2:] == ("a", "u", "s", ["n"])
    assert "AND agent = $3 AND user_id = $4 AND session_id = $5" in sql
    assert "NOT (row->>'sensitivity' IS NOT DISTINCT FROM 'high'" in sql


@pytest.mark.asyncio
async def test_heads_for_identity_read_the_readers_own_heads_of_a_set_a_limit_refuses(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`memory.bulk_get`'s heads of a shadow set a collection limit refuses the reader
    (`LabelScope.own_only`) are read on the rows the reader wrote: the set is bound once,
    beside the reader as the head's writer, so another writer's head of it is not read, as
    on ClickHouse. Fails when the statement names no writer column, which reads none."""
    from server.core import label_scope

    shadow = "n~derived"
    scope = LabelScope(
        targets=("n",), org="o", own_only={shadow: frozenset({13})}, own_actor="sa:x"
    )

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    await pg_memory.heads_for_identity(("o", "n", "a", "u", "s"), ["k"], scope=WHOLE_NAMESPACE)
    sql, args = fake.only()
    assert args.count([13]) == 1
    name, sets, writer = (f"${args.index(value) + 1}" for value in (shadow, [13], "sa:x"))
    assert (
        f"(namespace = {name}::text AND (row->>'label_set_id')::numeric = ANY({sets}::numeric[])"
        f" AND row->>'actor' = {writer}::text)"
    ) in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [True, False])
async def test_heads_for_identity_lets_in_a_requested_version_only_when_asked(
    fake: _PG, monkeypatch: pytest.MonkeyPatch, requested: bool
) -> None:
    """The reader holds an open publication request for a version in the shadow: the read
    binds that version's id by default, and with `requested` False binds none of it, as
    ClickHouse's `label_scope.where(..., requested=False)` renders it. Fails when the flag
    does not reach the label condition."""
    asked = str(uuid.uuid4())
    scope = LabelScope(
        targets=("n",),
        org="o",
        requested={"n~derived": (label_scope.RequestedRow(asked, 9, "c" * 64, "n"),)},
    )

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    await pg_memory.heads_for_identity(
        ("o", "n", "a", "*", "*"), ["k"], scope=WHOLE_NAMESPACE, requested=requested
    )
    _sql, args = fake.only()
    assert any(uuid.UUID(asked) in a for a in args if isinstance(a, list)) is requested


@pytest.mark.asyncio
async def test_heads_for_identity_reads_nothing_for_unstorable_text(fake: _PG) -> None:
    assert (
        await pg_memory.heads_for_identity(("o", "n", "a", "u", "s"), [NUL], scope=OWN_USER) == {}
    )
    assert (
        await pg_memory.heads_for_identity((NUL, "n", "a", "u", "s"), ["k"], scope=OWN_USER) == {}
    )
    assert fake.calls == []


@pytest.mark.asyncio
async def test_served_ids_at_reads_the_served_heads_at_exact_identities(fake: _PG) -> None:
    """The ids of the heads served at exact identities: each key one lookup under the name
    its head is stored under, inside the label condition, a deleted head and a head of a
    status no read serves left out. An identity and a target Postgres cannot store are
    bound nowhere."""
    fake.rows = [{"mid": "b"}, {"mid": "a"}]
    idents = [("n", "a", "-", "-", "k"), ("n", "a", "u", "s", "k2"), (NUL, "a", "-", "-", "k")]
    label = LabelScope(targets=("n", NUL))
    assert await pg_memory.served_ids_at("o", idents, label) == ["a", "b"]
    sql, args = fake.only()
    assert args == (
        ["o", "o"],
        ["n", "n"],
        ["a", "a"],
        ["-", "u"],
        ["-", "s"],
        ["k", "k2"],
        ["active", "conflicted"],
        ["n"],
    )
    assert sql.startswith(f"SELECT DISTINCT c.memory_id::text AS mid {pg_memory._EXACT_KEYS} ")
    assert "WHERE (namespace = ANY($8::text[])) AND" in sql
    assert "row->>'tombstoned_at' IS NULL" in sql
    assert "coalesce(row->>'status', 'active') = ANY($7::text[])" in sql


@pytest.mark.asyncio
async def test_served_ids_at_reads_a_shadow_on_the_label_columns_the_scope_names(
    fake: _PG,
) -> None:
    """Each scope's condition on a head of the target's derived shadow is in the statement:
    the sets it reads, the reader as the writer of a set it reads on its own rows alone, and
    no head with a removal for a scope that holds none. Fails when the read names the
    targets alone, which serves another reader's labelled head."""
    ident, shadow = [("n", "a", "-", "-", "k")], shadow_of("n")
    own = LabelScope(targets=("n",), org="o", own_only={shadow: frozenset({13})}, own_actor="sa:x")
    for scope, bound, condition in (
        (
            LabelScope(targets=("n",), shadows={shadow: (7,)}),
            (shadow, [7]),
            "(namespace = ANY($8::text[]) OR (namespace = $9::text AND "
            "(row->>'label_set_id')::numeric = ANY($10::numeric[])))",
        ),
        (
            own,
            (shadow, [13], "sa:x"),
            "(namespace = ANY($8::text[]) OR (namespace = $9::text AND "
            "(row->>'label_set_id')::numeric = ANY($10::numeric[]) "
            "AND row->>'actor' = $11::text))",
        ),
        (
            LabelScope(targets=("n",), summary_unread=True),
            (),
            "((namespace = ANY($8::text[])) AND "
            "coalesce(jsonb_array_length((row->'reach_removed')), 0) = 0)",
        ),
    ):
        fake.calls.clear()
        await pg_memory.served_ids_at("o", ident, scope)
        sql, args = fake.only()
        assert args[7:] == (["n"], *bound)
        assert f" WHERE {condition} AND row->>'tombstoned_at' IS NULL" in sql


@pytest.mark.asyncio
async def test_served_heads_at_reads_the_served_heads_inside_the_read_scope(fake: _PG) -> None:
    """The heads served at exact identities, decoded: the statement of `served_ids_at` with
    the head's typed columns and its row less the ciphertext, narrowed to the read scope's
    user and session. Fails when a narrowed reader is served a head of another user or
    session at an identity it names, or when the read selects a content key: it judges the
    plain fields alone, and a sealed row's head holds no content in a sealed field."""
    mid = str(uuid.uuid4())
    typed = _head(memory_id=mid, content_sha256="ab")
    plain = pg_memory.encode_row({"tags": ["repo:x"], "lock_until": datetime(2026, 1, 1)})
    fake.rows = [{**{col: typed.get(col, "") for col in TYPED_HEAD_FIELDS}, "row": plain}]
    idents = [("n", "a", "u", "s", "k"), (NUL, "a", "-", "-", "k")]
    label = LabelScope(targets=("n",))
    (head,) = await pg_memory.served_heads_at("o", idents, label=label, scope=OWN_SESSION)
    assert (head["memory_id"], head["tags"], head["lock_until"]) == (
        mid,
        ["repo:x"],
        datetime(2026, 1, 1),
    )
    assert (head["status"], [f for f in CONTENT_FIELDS if head.get(f)]) == ("active", [])
    sql, args = fake.only()
    assert args == (
        ["o"],
        ["n"],
        ["a"],
        ["u"],
        ["s"],
        ["k"],
        ["active", "conflicted"],
        ["n"],
        "u",
        "s",
    )
    assert sql.startswith(
        f"SELECT {pg_memory._HEAD_TYPED}, c.row - '{SEALED}' AS row {pg_memory._EXACT_KEYS} "
    )
    assert "content_key" not in sql
    assert sql.endswith(
        " WHERE (namespace = ANY($8::text[])) AND row->>'tombstoned_at' IS NULL "
        "AND coalesce(row->>'status', 'active') = ANY($7::text[]) "
        "AND user_id = $9 AND session_id = $10"
    )
    fake.calls.clear()
    await pg_memory.served_heads_at("o", idents, label=label, scope=WHOLE_NAMESPACE)
    sql, args = fake.only()
    assert len(args) == 8 and sql.endswith("= ANY($7::text[])")


@pytest.mark.asyncio
async def test_served_versions_at_reads_the_version_and_redaction_of_each_served_head(
    fake: _PG,
) -> None:
    """The version of the head served at each exact identity and whether it is redacted, by
    the identity: the statement of `served_ids_at` with the identity, the version and the
    redaction state alone, under no read scope. An identity the authority serves no head
    at is absent."""
    fake.rows = [
        _head(memory_key="k", version=7, redacted=False),
        _head(memory_key="k2", version=3, redacted=True),
    ]
    fake.projects = True
    idents = [("n", "a", "u", "s", "k"), ("n", "a", "u", "s", "k2"), ("n", "a", "u", "s", "k3")]
    label = LabelScope(targets=("n",))
    served = await pg_memory.served_versions_at("o", idents, label)
    assert served == {idents[0]: (7, False), idents[1]: (3, True)}
    sql, args = fake.only()
    assert args[5:] == (["k", "k2", "k3"], ["active", "conflicted"], ["n"])
    assert sql == (
        "SELECT c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, c.version, "
        f"c.row->>'redacted_at' IS NOT NULL AS redacted {pg_memory._EXACT_KEYS} "
        "WHERE (namespace = ANY($8::text[])) "
        "AND row->>'tombstoned_at' IS NULL "
        "AND coalesce(row->>'status', 'active') = ANY($7::text[])"
    )


@pytest.mark.asyncio
async def test_heads_holding_at_reads_any_head_that_holds_the_id_asked_at_its_identity(
    fake: _PG,
) -> None:
    """The heads at exact identities, each while it holds the id asked for there, opened
    and decoded: a deleted head and a head of a status no read serves are read too, inside
    the label condition and the read scope, and the statement keeps the heads that hold an
    id asked for. Fails when a head is answered that holds an id asked for at another
    identity, or when the statement leaves a deleted or retired head out."""
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    gone = _head(memory_id=first, status="superseded", tombstoned_at=datetime(2026, 1, 1))
    fake.rows = [_record(gone), _record(_head(memory_key="k2", memory_id=first, value="text"))]
    memories = [
        ("n", "a", "u", "s", "k", first),
        ("n", "a", "u", "s", "k", second),
        ("n", "a", "u", "s", "k2", second),
        (NUL, "a", "u", "s", "k", first),
    ]
    label = LabelScope(targets=("n",))
    heads = await pg_memory.heads_holding_at("o", memories, label=label, scope=OWN_USER)
    assert [(h["memory_key"], h["memory_id"], h["status"]) for h in heads] == [
        ("k", first, "superseded")
    ]
    assert heads[0]["tombstoned_at"] == datetime(2026, 1, 1)
    sql, args = fake.only()
    assert args == (
        ["o", "o"],
        ["n", "n"],
        ["a", "a"],
        ["u", "u"],
        ["s", "s"],
        ["k", "k2"],
        ["n"],
        "u",
        sorted([uuid.UUID(first), uuid.UUID(second)], key=str),
    )
    assert sql == (
        f"SELECT {pg_memory.HEAD_COLUMNS} {pg_memory._EXACT_KEYS} "
        "WHERE (namespace = ANY($7::text[])) AND user_id = $8 AND c.memory_id = ANY($9::uuid[])"
    )


@pytest.mark.asyncio
async def test_listed_heads_holding_at_reads_the_listed_heads_that_hold_the_id_asked_there(
    fake: _PG,
) -> None:
    """The served heads at exact identities that a file listing shows, each while it holds
    the id asked for there, decoded: the statement of `served_ids_at` with the head's typed
    columns and its row less the ciphertext, kept while the head holds an id asked for, is
    not deleted, unexpired, inside its validity and not labelled 'high'. Fails when a head
    is answered that holds an id asked for at another identity, when the listing rule
    leaves a deleted head to the served part of the statement, or when the read selects a
    ciphertext or a content key: it judges the plain fields alone."""
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    plain = pg_memory.encode_row({"tags": ["repo:x"], "verified_at": datetime(2026, 1, 1)})

    def stored(**typed: Any) -> dict[str, Any]:
        head = _head(content_sha256="ab", **typed)
        return {**{col: head.get(col, "") for col in TYPED_HEAD_FIELDS}, "row": plain}

    fake.rows = [stored(memory_id=first), stored(memory_key="k2", memory_id=first)]
    memories = [
        ("n", "a", "u", "s", "k", first),
        ("n", "a", "u", "s", "k2", second),
        (NUL, "a", "u", "s", "k", first),
    ]
    label = LabelScope(targets=("n", NUL))
    (head,) = await pg_memory.listed_heads_holding_at("o", memories, label=label)
    assert (head["memory_key"], head["memory_id"], head["tags"], head["verified_at"]) == (
        "k",
        first,
        ["repo:x"],
        datetime(2026, 1, 1),
    )
    assert (head["status"], [f for f in CONTENT_FIELDS if head.get(f)]) == ("active", [])
    sql, args = fake.only()
    assert args == (
        ["o", "o"],
        ["n", "n"],
        ["a", "a"],
        ["u", "u"],
        ["s", "s"],
        ["k", "k2"],
        ["active", "conflicted"],
        ["n"],
        sorted([uuid.UUID(first), uuid.UUID(second)], key=str),
    )
    assert sql == (
        f"SELECT {pg_memory._HEAD_TYPED}, c.row - '{SEALED}' AS row {pg_memory._EXACT_KEYS} "
        "WHERE (namespace = ANY($8::text[])) AND row->>'tombstoned_at' IS NULL "
        "AND coalesce(row->>'status', 'active') = ANY($7::text[]) "
        "AND c.memory_id = ANY($9::uuid[]) "
        "AND row->>'tombstoned_at' IS NULL "
        "AND NOT coalesce((row->>'expires_at')::timestamp <= (now() AT TIME ZONE 'UTC'), false) "
        "AND coalesce((row->>'valid_to')::timestamp > (now() AT TIME ZONE 'UTC'), true) "
        "AND row->>'sensitivity' IS DISTINCT FROM 'high'"
    )


@pytest.mark.asyncio
async def test_the_reads_at_identities_send_nothing_they_cannot_store_or_name(fake: _PG) -> None:
    """An identity, an org or a target Postgres cannot store holds no head, and a scope
    that names no target serves none: no read at identities sends a statement."""
    ident = ("n", "a", "-", "-", "k")
    mid = str(uuid.uuid4())
    named = LabelScope(targets=("n",))
    for org, idents, label in (
        ("o", [(NUL, *ident[1:])], named),
        (NUL, [ident], named),
        ("o", [ident], LabelScope(targets=(NUL,))),
        ("o", [], named),
        ("o", [ident], _ORG_WIDE),
    ):
        assert await pg_memory.served_ids_at(org, idents, label) == []
        assert await pg_memory.served_versions_at(org, idents, label) == {}
        assert (
            await pg_memory.served_heads_at(org, idents, label=label, scope=WHOLE_NAMESPACE) == []
        )
        memories = [(*i, mid) for i in idents]
        assert (
            await pg_memory.heads_holding_at(org, memories, label=label, scope=WHOLE_NAMESPACE)
            == []
        )
        assert await pg_memory.listed_heads_holding_at(org, memories, label=label) == []
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_page_of_live_heads_narrows_and_continues_after_a_key(fake: _PG) -> None:
    fake.rows = [_record(_head())]
    after = ("o", "n", "a", "u", "s", "k0")
    page = await pg_memory.live_heads_in("o", "n", user_id="u", agent="a", after=after, limit=5)
    assert [h["memory_key"] for h in page] == ["k"]
    sql, args = fake.only()
    assert args == ("o", "n", 5, "u", "a", "a", "u", "s", "k0")
    assert "(agent, user_id, session_id, memory_key) > ($6, $7, $8, $9)" in sql


@pytest.mark.asyncio
async def test_a_first_page_of_live_heads_reads_the_whole_namespace(fake: _PG) -> None:
    await pg_memory.live_heads_in("o", "n")
    sql, args = fake.only()
    assert args == ("o", "n", 1000) and "user_id =" not in sql and ") >" not in sql


# The columns of a head's key after its org and namespace, in the order a page sorts by.
_PAGE_KEY = ("agent", "user_id", "session_id", "memory_key")


@pytest.mark.asyncio
async def test_a_served_page_takes_the_next_heads_by_key_and_ends_at_their_largest(
    fake: _PG,
) -> None:
    """Fails when the page takes its heads in another order than the key's, so its LIMIT
    takes any of them and the next page starts past heads it did not take, or when the key
    it ends at is not its largest, so the next page repeats heads of this one. The inner
    page sorts by the key before its LIMIT, the key it ends at is its largest by the same
    columns, and the next page starts after that key. A page that serves no head answers
    that key alone; an empty page answers no key."""
    end = dict(zip((f"next_{c}" for c in _PAGE_KEY), ("a", "u", "s", "k9"), strict=True))
    served = {**_record(_head(memory_key="k1")), **end}
    hidden = {**dict.fromkeys(_record(_head())), **end}
    after = ("o", "n", "a", "u", "s", "k0")
    scope = LabelScope(targets=("n",))
    fake.rows = [served]
    page, cursor = await pg_memory.served_heads_page("o", "n", scope, after=after, limit=5)
    assert ([h["memory_key"] for h in page], cursor) == (["k1"], ("o", "n", "a", "u", "s", "k9"))
    fake.rows = [hidden]
    assert await pg_memory.served_heads_page("o", "n", scope, after=after, limit=5) == (
        [],
        ("o", "n", "a", "u", "s", "k9"),
    )
    fake.rows = []
    assert await pg_memory.served_heads_page("o", "n", scope, after=after, limit=5) == ([], None)
    fake.calls = fake.calls[-1:]
    sql, args = fake.only()
    assert args[:7] == ("o", "n", 5, "a", "u", "s", "k0")
    flat = " ".join(sql.split())
    key = ", ".join(f"c.{c}" for c in _PAGE_KEY)
    assert (
        f"AND ({key}) > ($4, $5, $6, $7) ORDER BY c.org, c.namespace, {key} LIMIT $3 )" in flat
    ), flat
    largest = ", ".join(f"{c} DESC" for c in _PAGE_KEY)
    assert f"SELECT {', '.join(_PAGE_KEY)} FROM page ORDER BY {largest} LIMIT 1 )" in flat, flat
    named = ", ".join(f"tail.{c} AS next_{c}" for c in _PAGE_KEY)
    assert f"SELECT {named}, h.* FROM tail LEFT JOIN LATERAL" in flat, flat


@pytest.mark.asyncio
async def test_a_page_of_swept_heads_walks_the_primary_key_from_its_cursor(fake: _PG) -> None:
    """Fails when a blacklist sweep's page of live heads, of every namespace of an org or of
    one, is read in another order than the primary key's, (org, namespace, agent, user_id,
    session_id, memory_key), or continues after a key by a condition that is not that
    key's own row comparison: the read could then not start at the cursor in
    `memory_current_pkey` and stop at the page, and would sort the scope's heads first. The
    plan is checked against a real Postgres (`test_pg_authority.py`)."""
    after = ("o", "n", "a", "u", "s", "k0")
    await pg_memory.swept_heads("o", None, after=after, limit=5)
    sql, args = fake.only()
    assert args == ("o", 5, "n", "a", "u", "s", "k0")
    order = "ORDER BY c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key"
    assert sql.rsplit(" WHERE ", 1)[1] == (
        "c.org = $1 AND (c.namespace, c.agent, c.user_id, c.session_id, c.memory_key) > "
        f"($3, $4, $5, $6, $7) AND c.row->>'tombstoned_at' IS NULL {order} LIMIT $2"
    )
    fake.calls.clear()
    await pg_memory.swept_heads("o", "n", after=after, limit=5)
    sql, args = fake.only()
    assert args == ("o", "n", 5, "a", "u", "s", "k0")
    assert sql.rsplit(" WHERE ", 1)[1] == (
        "c.org = $1 AND c.namespace = $2 AND (c.agent, c.user_id, c.session_id, c.memory_key) "
        f"> ($4, $5, $6, $7) AND c.row->>'tombstoned_at' IS NULL {order} LIMIT $3"
    )
    fake.calls.clear()
    await pg_memory.swept_heads("o", None, after=None, limit=1000)
    sql, args = fake.only()
    assert args == ("o", 1000) and ") >" not in sql
    assert await pg_memory.swept_heads(NUL, None, after=None, limit=10) == []
    assert await pg_memory.swept_heads("o", NUL, after=None, limit=10) == []
    assert len(fake.calls) == 1  # Postgres holds no such name: nothing sent


@pytest.mark.asyncio
async def test_a_swept_head_is_read_sealed_and_opened_to_what_the_sweep_judges(
    fake: _PG,
) -> None:
    """Fails when a blacklist sweep's read of a head selects more than the sweep judges (the
    whole row, the usage counters), or hands the driver JSON to decode on the event loop,
    or when the head opened lacks a field the sweep judges it by: its value, its status,
    its label and writer (`label_scope.admits`), or what protects it
    (`protection.is_protected`)."""
    row = projection_row(**{**_head(), "value": '"the secret"', "pinned": 1})
    stored = sealed(pg_memory.encode_row(row))
    fields = [f for f in pg_memory.SWEPT_FIELDS if f not in CONTENT_FIELDS]
    fake.rows = [
        {
            **{col: row[col] for col in TYPED_HEAD_FIELDS},
            "row": json.dumps({f: stored[f] for f in (*fields, SEALED) if f in stored}),
            "content_key": CONTENT_KEY,
        }
    ]
    (record,) = await pg_memory.swept_heads("o", "n", after=None, limit=10)
    sql, _ = fake.only()
    columns = sql.split(" FROM loom.memory_current c ", 1)[0]
    assert "::text AS row" in columns and "c.row," not in columns
    assert "memory_usage_counters" not in sql and "LATERAL" not in sql
    for field in fields:
        assert f"'{field}', c.row->'{field}'" in columns, field
    head = pg_memory.open_swept(record)
    assert (head["value"], head["pinned"], head["status"]) == ('"the secret"', 1, row["status"])
    assert {f: head[f] for f in pg_memory.SWEPT_FIELDS} == {
        f: pg_memory.decode_row(pg_memory.encode_row(row))[f] for f in pg_memory.SWEPT_FIELDS
    }


@pytest.mark.asyncio
async def test_the_kept_heads_of_a_shadow_are_one_count(fake: _PG) -> None:
    """Fails when the count reads a head that is gone, or one whose entry only starts as a
    person's or only ends as a kept one: `reads.kept_row_count` counts neither."""
    fake.rows = [{"count": 2}]
    assert await pg_memory.kept_head_count("o", "n~derived") == 2
    sql, args = fake.only()
    assert args == ("o", "n~derived", "user:", "#kept", len("#kept"))
    assert "tombstoned_at' IS NULL" in sql
    assert "starts_with(e.entry, $3) AND right(e.entry, $5) = $4" in sql
    fake.calls.clear()
    assert await pg_memory.kept_head_count(NUL, "n~derived") == 0
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("servable", [True, False])
async def test_chunk_heads_group_each_writers_values(fake: _PG, servable: bool) -> None:
    """A writer with no head the read serves answers a row with no content; one holding a
    head the request's label scope leaves out is reported apart, and only by the read
    that takes that scope."""
    ident = {"namespace": "n", "agent": "a", "user_id": "u", "memory_key": "k"}
    fake.rows = [
        {
            **ident,
            "content": _sealed(value='{"x": 1}'),
            "content_key": CONTENT_KEY,
            "memory_type": "semantic",
            "hidden": False,
        },
        {
            **ident,
            "content": _sealed(value="plain text"),
            "content_key": CONTENT_KEY,
            "memory_type": None,
            "hidden": False,
        },
        {
            **ident,
            "memory_key": "j",
            "content": None,
            "content_key": None,
            "memory_type": None,
            "hidden": servable,
        },
    ]
    # Each row holds only the columns the statement selects, as asyncpg returns it.
    fake.selects = True
    writers = [("n", "a", "u", "k"), ("n", "a", "u", "j")]
    out = await pg_memory.chunk_heads("o", writers, servable=servable)
    apart = {("n", "a", "u", "j")} if servable else set()
    assert out == ({("n", "a", "u", "k"): [({"x": 1}, "semantic"), ("plain text", "")]}, apart)
    sql, args = fake.only()
    # Each writer's key under its other name too, where a labelled write moves it.
    assert args[:6] == ("o", ["n", "n"], ["a", "a"], ["u", "u"], ["k", "j"], ["n~derived"] * 2)
    # A move's deletion tells the search to probe the other name, by its trace.
    assert (args[6:7] == ("superseded:label",)) is servable
    # Search serves only unexpired heads it may show; the check of a writer reads them all.
    assert ("rejected" in sql) is servable
    assert ("AND NOT coalesce(" in sql) is servable
    # Whether a writer holds a head left out, or a move's deletion whose key holds one
    # under its other name: one probe a writer, which stops at the first, run with the
    # writers apart from their heads.
    probe = " LIMIT 1) w ON true OFFSET 0) h LEFT JOIN LATERAL ("
    assert (probe in sql and "coalesce(w.hidden, false) AS hidden" in sql) is servable
    moved = (
        "(c.row->>'tombstoned_at' IS NOT NULL AND c.row->>'source_trace' = $7 "
        "AND EXISTS (SELECT 1 FROM loom.memory_current o WHERE o.org = $1 "
        "AND o.namespace = h.other AND o.agent = c.agent AND o.user_id = c.user_id "
        "AND o.session_id = c.session_id AND o.memory_key = c.memory_key "
        "AND (o.row->>'tombstoned_at' IS NULL OR o.version > c.version) "
        "AND NOT coalesce("
    )
    assert (moved in sql) is servable
    assert " OFFSET 0) h LEFT JOIN LATERAL (" in sql and "h.hidden FROM (SELECT " in sql
    # Each writer's heads by index, in a probe the planner cannot flatten into a join.
    assert "LEFT JOIN LATERAL (" in sql and sql.endswith(" OFFSET 0) head ON true")
    assert await pg_memory.chunk_heads("o", []) == ({}, set())


_DUP_ROWS = [
    RowKey("n", "a", "u", "s", "k2"),
    RowKey("n", "a", "u", "s2", "k1"),
    RowKey("n", "a", "v", "s", "k1"),
    RowKey("n", "a", "u", "s", "k2"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope, narrowed",
    [
        (WHOLE_NAMESPACE, ""),
        (OWN_USER, " AND user_id = $8"),
        (OWN_SESSION, " AND user_id = $8 AND session_id = $9"),
    ],
)
async def test_duplicate_status_reads_each_row_once_on_its_exact_key(
    fake: _PG, scope: ReadFilters, narrowed: str
) -> None:
    fake.rows = [
        {**dict(zip(RowKey._fields, _DUP_ROWS[0], strict=True)), "row_status": "duplicate"},
        {**dict(zip(RowKey._fields, _DUP_ROWS[1], strict=True)), "row_status": "active"},
    ]
    found = await pg_memory.duplicate_status("o", _DUP_ROWS, scope=scope)
    assert [(f.memory_key, f.status) for f in found] == [("k2", "duplicate"), ("k1", "active")]
    sql, args = fake.only()
    assert list(zip(*args[:6], strict=True)) == [("o", *r) for r in sorted(set(_DUP_ROWS))]
    assert pg_memory._EXACT_KEYS in sql
    # The rows' namespaces, under the request's label scope of their targets.
    assert args[6] == ["n"]
    assert sql.endswith(
        "WHERE c.row->>'tombstoned_at' IS NULL AND (c.namespace = ANY($7::text[]))" + narrowed
    )


@pytest.mark.asyncio
async def test_duplicate_status_sends_nothing_for_rows_it_cannot_hold(fake: _PG) -> None:
    rows = [RowKey("n", "a", "u", "s", ""), RowKey("n", NUL, "u", "s", "k")]
    assert await pg_memory.duplicate_status("o", rows, scope=OWN_USER) == []
    assert await pg_memory.duplicate_status(NUL, [_DUP_ROWS[0]], scope=OWN_USER) == []
    assert await pg_memory.duplicate_status("o", [], scope=WHOLE_NAMESPACE) == []
    assert fake.calls == []


@pytest.mark.asyncio
async def test_head_by_key_under_the_wildcard_agent_keeps_a_named_user_and_session(
    fake: _PG,
) -> None:
    assert await pg_memory.head_by_key(("o", "n", "*", "u", "s", "k"), scope=OWN_USER) is None
    sql, args = fake.only()
    assert args == ("o", "k", "u", "s", ["n"], "u") and "agent =" not in sql
    assert "AND user_id = $3 AND session_id = $4 AND (namespace = ANY($5::text[]))" in sql
    # '-' and '*' open the axis: the defaults read as before.
    for user, session in (("-", "-"), ("*", "*")):
        fake.calls.clear()
        await pg_memory.head_by_key(("o", "n", "*", user, session, "k"), scope=WHOLE_NAMESPACE)
        sql, args = fake.only()
        assert args == ("o", "k", ["n"]) and "user_id =" not in sql and "session_id =" not in sql


@pytest.mark.asyncio
async def test_head_by_key_of_one_identity(fake: _PG) -> None:
    fake.rows = [_record(_head())]
    head = await pg_memory.head_by_key(
        ("o", "n", "a", "u", "s", "k"),
        scope=WHOLE_NAMESPACE,
        include_tombstoned=True,
        include_expired=False,
    )
    assert head is not None and head["memory_key"] == "k"
    sql, args = fake.only()
    assert args == ("o", "k", "a", "u", "s", ["n"])
    # tombstoned heads kept, expired ones left out
    assert "AND row->>'tombstoned_at' IS NULL" not in sql and "AND NOT" in sql
    assert await pg_memory.head_by_key(("o", "n", "a", "u", "s", NUL), scope=OWN_USER) is None


# The kept heads statements of the ladder and of a read at a past time, each asked once
# for a key whose shadow head is under the kept set 8 and once for one whose head is not,
# with the placeholder of their kept sets.
_KEPT_READS: dict[str, tuple[Callable[[str], Awaitable[Any]], str]] = {
    "ladder": (
        lambda key: pg_memory.kept_heads_at_keys(
            "o", "n~derived", [key], [8], scope=WHOLE_NAMESPACE
        ),
        "$4",
    ),
    "past time": (
        lambda key: pg_memory.heads_with_undelivered(
            "o", "n~derived", [("a", "-", "-", key)], [8], scope=WHOLE_NAMESPACE
        ),
        "$7",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("read", list(_KEPT_READS))
async def test_a_kept_heads_statement_reads_the_backlog_by_the_scope_alone(
    fake: _PG, read: str
) -> None:
    """A request with a kept set of the shadow it does not read sends the same statement
    whether or not a head under that set is among the asked keys, and the statement reads
    and matches the asked keys' undelivered backlog by that list of sets alone: the backlog
    tests the parameter and names no head, each of its rows is tested against the heads by
    a sub-select that `IS TRUE` keeps from becoming a join, beside a row that matches no
    row key, on integer markers, and a branch that returns no row counts what that test
    keeps, so the backlog is read and tested for every asked key alike. Fails when the
    backlog is gated on a kept head among the asked keys (`EXISTS (SELECT 1 FROM kept)`),
    when it is matched by a join with the heads, which a plan skips where no head is found,
    when the count reads the backlog alone, when the sub-select holds the heads alone,
    whose empty hash table answers each row without hashing it, or when the marker is a
    bool, which Postgres folds out of the test so that it hashes nothing and each row scans
    every head: the backlog, the pass that matches it, or each row's probe, is then read or
    paid by what the heads hold, which a read that runs past its time limit tells apart."""
    send, kept_sets = _KEPT_READS[read]
    await send("kept")
    await send("other")
    (kept_sql, kept_args), (other_sql, other_args) = fake.calls
    assert kept_sql == other_sql
    assert [a for a in kept_args if a != ["kept"]] == [a for a in other_args if a != ["other"]]
    backlog, undelivered = _kept_ctes(kept_sql)
    assert backlog.rstrip().endswith(f"WHERE cardinality({kept_sets}::numeric[]) > 0")
    assert "kept" not in backlog
    assert "JOIN kept" not in undelivered
    assert (
        "WHERE ((b.agent, b.user_id, b.session_id, b.memory_key, 1) IN ( SELECT agent,"
        " user_id, session_id, memory_key, 1 FROM kept UNION ALL SELECT '', '', '', '', 0))"
        " IS TRUE" in " ".join(undelivered.split())
    )
    assert kept_sql.endswith("WHERE (SELECT count(*) FROM undelivered) < 0")


# How each kept heads statement reads the journal: by the asked memory keys, or by the
# memory keys of the asked identities.
_JOURNAL_BY_KEY = {
    "ladder": "j.memory_key = ANY($3::text[])",
    "past time": "j.memory_key = ANY($6::text[])",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("read", list(_KEPT_READS))
async def test_a_kept_heads_statement_reads_the_journal_and_deliveries_of_the_asked_keys(
    fake: _PG, read: str
) -> None:
    """A kept heads statement reads the journal rows of the asked keys alone, on the
    journal's row key index (`memory_journal_by_key`), and the delivery of each by its
    primary key, in a lateral sub-select that `OFFSET 0` keeps from becoming a join that a
    plan could hash over the whole table. Neither read names the kept heads, so both run
    for each asked key whether or not it holds one. Fails when the deliveries are read by
    the namespace and their state (the shadow's whole owed and parked backlog, whose size
    then sets every such read's time, and grows while ClickHouse refuses inserts), when the
    journal is read by anything but the asked keys, when it reads the empty partitions
    ahead, or when either read is driven by the kept heads found."""
    send, _ = _KEPT_READS[read]
    await send("kept")
    ((sql, _),) = fake.calls
    flat = " ".join(sql.split())
    probe = f"FROM loom.memory_deliveries d WHERE {pg_memory._POINTED}"
    assert flat.count("loom.memory_deliveries") == flat.count(probe) == 1
    assert f"CROSS JOIN LATERAL ( SELECT {probe}" in flat
    probed = flat.split(probe, 1)[1].split(") d", 1)[0]
    assert probed.rstrip().endswith("OFFSET 0") and "$" not in probed
    backlog, _ = _kept_ctes(sql)
    journal = " ".join(backlog.split()).split("FROM loom.memory_journal j", 1)[1].split(") j")[0]
    assert _JOURNAL_BY_KEY[read] in journal
    assert "kept" not in backlog
    # Only the partitions whose hour starts before an hour past the statement's start.
    assert f"AND {pg_memory._KEPT_JOURNAL_HOURS}" in journal


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["ladder", "past time"])
@pytest.mark.parametrize("asked", [1, pg_memory.KEPT_KEYS_MAX, pg_memory.KEPT_KEYS_MAX + 1])
async def test_a_kept_heads_statement_reads_at_most_its_cap_of_keys(
    fake: _PG, read: str, asked: int
) -> None:
    """Each kept heads statement reads at most `KEPT_KEYS_MAX` distinct asked keys, so its
    journal read is at most that many index descents into each partition it reads, and a
    request sends one statement for each such many of its keys, whatever the statements
    find, and answers every row each returns. A past-time read sends every asked identity
    of a key in one statement, so each key is read once. Fails when one statement reads
    every asked key, whose journal read then grows with the keys a request asks, when the
    statements sent depend on the rows found, when a statement's rows are lost, or when a
    key's identities are split across statements, which reads the key's journal rows
    twice."""
    keys = [f"k{n}" for n in range(asked)]
    for rows in ([], [{"memory_key": "k0"}]):
        fake.calls.clear()
        fake.rows = rows
        if read == "ladder":
            found = await pg_memory.kept_heads_at_keys(
                "o", "n~derived", keys, [8], scope=WHOLE_NAMESPACE
            )
            sent = [list(args[2]) for _, args in fake.calls]
        else:
            # Two identities of each key, the second agent's asked first.
            ids = [(agent, "-", "-", k) for agent in ("b", "a") for k in keys]
            found = await pg_memory.heads_with_undelivered(
                "o", "n~derived", ids, [8], scope=WHOLE_NAMESPACE
            )
            sent = []
            for _, args in fake.calls:
                identities = list(zip(args[2], args[3], args[4], args[5], strict=True))
                assert sorted(identities) == sorted(i for i in ids if i[3] in set(args[5]))
                sent.append(sorted(set(args[5])))
        assert [len(b) for b in sent] == [
            min(pg_memory.KEPT_KEYS_MAX, asked - at)
            for at in range(0, asked, pg_memory.KEPT_KEYS_MAX)
        ]
        assert sorted(k for b in sent for k in b) == sorted(keys)
        assert len(found) == len(rows) * len(sent)


def _kept_ctes(sql: str) -> tuple[str, str]:
    """The `backlog` and `undelivered` CTEs of a kept heads statement."""
    rest = sql.split("backlog AS MATERIALIZED (", 1)[1]
    backlog, rest = rest.split("), undelivered AS MATERIALIZED (", 1)
    return backlog, rest.split("\n)\nSELECT k.*", 1)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", list(_KEPT_READS))
async def test_a_kept_heads_statement_parses_only_the_kept_row_keys_revisions(
    fake: _PG, read: str
) -> None:
    """The backlog a kept heads statement reads keeps each journal row's payload as stored,
    and only a revision of a kept head's row key has its stored row parsed, once, in a
    sub-select that `OFFSET 0` keeps whole, before its fields are built. Fails when the
    backlog parses or builds each revision's fields, a cost every revision of the asked
    keys then pays on every such read, or when each field parses the payload again."""
    send, _ = _KEPT_READS[read]
    await send("kept")
    ((sql, _),) = fake.calls
    backlog, undelivered = _kept_ctes(sql)
    assert "j.payload" in backlog and "->" not in backlog and "jsonb_" not in backlog
    assert sql.count("payload->'row'") == 1
    parsed = " ".join(undelivered.split("FROM (", 1)[1].split())
    assert "b.payload->'row' AS stored" in parsed and parsed.endswith(
        "OFFSET 0 ) r GROUP BY r.agent, r.user_id, r.session_id, r.memory_key"
    )
    assert "payload" not in undelivered.split("FROM (", 1)[0]


@pytest.mark.asyncio
async def test_a_past_time_kept_heads_statement_reads_inside_the_read_scope(fake: _PG) -> None:
    """Fails when the past-time kept heads statement reads the shadow's heads outside the
    request's read scope and leaves the scope to its caller: a head outside it would join
    its row key's revisions in a statement the request sends."""
    ids = [("a", "u", "s", "k")]
    await pg_memory.heads_with_undelivered("o", "n~derived", ids, [8], scope=OWN_SESSION)
    sql, args = fake.only()
    kept = sql.split("), backlog AS MATERIALIZED (", 1)[0]
    assert "AND user_id = $8 AND session_id = $9" in kept
    assert args[6:] == ([8], "u", "s")


@pytest.mark.asyncio
async def test_the_search_barrier_reads_the_namespaces_asked_for(fake: _PG) -> None:
    fake.rows = [{"kind": "behind", "scope": "n", "generation": 4}]
    seen = await pg_memory.barrier("o", ["n", NUL], pg_memory.SEARCHED)
    assert seen == pg_memory.Barrier({"n": 4})
    sql, args = fake.only()
    assert args == ("o", pg_memory.SEARCHED, ["n"]) and "g.scope = ANY($3::text[])" in sql
    fake.calls.clear()
    await pg_memory.barrier("o", None, pg_memory.SEARCHED)
    sql, args = fake.only()
    assert len(args) == 2 and "ANY(" not in sql
    # A search's parked probe: the whole org's parked deliveries of live heads, or for a
    # history search any revision's but one with its payload cleared. Whether a parked one
    # is a live head's is read from the journal, which every partition of plans, only once
    # the first statement found one parked.
    fake.calls.clear()
    fake.rows = [{"kind": "parked", "scope": None, "generation": None}]
    seen = await pg_memory.barrier("o", None, pg_memory.SEARCHED, parked="heads")
    assert seen == pg_memory.Barrier({}, parked=True)
    (sql, args), (live, live_args) = fake.calls
    assert "ANY(" not in sql and len(args) == 2
    assert "memory_journal" not in sql and "memory_current" not in sql
    assert pg_memory.PAYLOAD_CLEARED not in sql
    assert live_args == ("o", pg_memory.SEARCHED)
    assert "JOIN loom.memory_journal j ON" in live and "JOIN loom.memory_current c" in live
    fake.calls.clear()
    fake.rows = []
    seen = await pg_memory.barrier("o", ["n"], pg_memory.SEARCHED, parked="heads")
    assert seen == pg_memory.Barrier({})
    sql, args = fake.only()  # none parked: the journal is not read
    assert "memory_journal" not in sql
    fake.calls.clear()
    await pg_memory.barrier("o", ["n"], pg_memory.MEMORY_ROW, parked="history")
    sql, args = fake.only()
    assert args == ("o", pg_memory.MEMORY_ROW, ["n"]) and "d.namespace = ANY($3" in sql
    assert "memory_current" not in sql and f"<> '{pg_memory.PAYLOAD_CLEARED}'" in sql
    assert await pg_memory.barrier(NUL, None, pg_memory.SEARCHED) == pg_memory.Barrier({})
    assert len(fake.calls) == 1  # Postgres holds no such org: nothing sent


@pytest.mark.asyncio
async def test_the_redacted_versions_still_owed_are_one_read_of_every_orgs_deliveries(
    fake: _PG,
) -> None:
    """Which revision, if any, still owes ClickHouse a memory row redacted at least so many
    seconds ago is one statement with the seconds as its only argument, over the
    deliveries of every org: those still owed, and the parked ones but one parked with its
    payload cleared, that owe the memory row, each followed to the journal row it points
    at by a probe. A delivery counts when its row carries `redacted_at`, a time that long
    before Postgres's now, with a reason that does not start with the marker of an
    `anonymize` expiry, is no folded profile version, and has a version drawn no later
    than that time. The answer is the org and namespace of the statement's row, None with
    no row."""
    fake.rows = [{"org": "acme", "namespace": "n1"}]
    assert await pg_memory.redacted_owed(90.5) == ("acme", "n1")
    sql, args = fake.only()
    assert args == (90.5,)
    assert sql.startswith("SELECT d.org, d.namespace FROM loom.memory_deliveries d ")
    assert f"d {pg_memory._journal_probe(pg_memory._POINTED)} WHERE " in sql
    # Every org's: the statement names an org only to answer it and to follow its row.
    assert "d.org" not in sql.removeprefix("SELECT d.org").replace(pg_memory._POINTED, "")
    cleared = f"d.last_error <> '{pg_memory.PAYLOAD_CLEARED}'"
    owed, parked = pg_memory._OWED_DELIVERY, pg_memory._PARKED_DELIVERY
    assert f"(({owed}) OR ({parked} AND {cleared}))" in sql
    assert f"AND d.targets & {pg_memory.MEMORY_ROW} <> 0 " in sql
    # The journal row's fields on the probe's alias, so a delivery column of one of their
    # names cannot make the statement ambiguous.
    row = "(j.payload->'row')->>"
    # Stamped by a redaction: redacted, and not with the expiry's marker. A redacted row
    # that stores no reason reads NULL there, which is not the marker.
    assert (
        f"AND ({row}'redacted_at' IS NULL "
        f"OR starts_with({row}'redaction_reason', '{ANONYMIZED_REASON}')) IS NOT TRUE "
    ) in sql
    # A folded profile version names no operand; a row that stores no type is not one.
    assert (
        f"AND (j.agent = '-' AND {row}'memory_type' = 'profile' "
        f"AND starts_with({row}'source_trace', 'profile.fold:')) IS NOT TRUE "
    ) in sql
    by = "now() - make_interval(secs => $1)"
    assert sql.endswith(
        f"AND ({row}'redacted_at')::timestamp AT TIME ZONE 'UTC' <= {by} "
        f"AND j.version <= (extract(epoch FROM {by}) * 1000000000)::bigint LIMIT 1"
    )

    fake.calls.clear()
    fake.rows = []
    assert await pg_memory.redacted_owed(90.5) is None
    assert fake.only() == (sql, args)


@pytest.mark.asyncio
async def test_head_by_id_answers_none_for_an_id_it_cannot_hold(fake: _PG) -> None:
    assert await pg_memory.head_by_id("not-a-uuid", scope=OWN_USER, org="o", namespace="n") is None
    mid = str(uuid.uuid4())
    assert await pg_memory.head_by_id(mid, scope=OWN_USER, org=NUL, namespace="n") is None
    assert fake.calls == []
    fake.rows = [_record(_head(memory_id=mid))]
    head = await pg_memory.head_by_id(mid, scope=OWN_USER, org="o", namespace="n")
    assert head is not None and str(head["memory_id"]) == mid
    _, args = fake.only()
    assert args == (uuid.UUID(mid), "o", ["n"], "u")


# Fails when the read by id orders the namespace's head and its derived shadow's by version
# alone: at one version Postgres may answer either. What judges the two apart
# (`reads.served_heads_by_ids`, the worklist's declined publication requests) gives that tie
# to the namespace's own head, whose name sorts first: the column compares bytes
# (`COLLATE "C"` in `loom.memory_current`), as ClickHouse orders a String.
@pytest.mark.asyncio
async def test_head_by_id_gives_a_version_tie_to_the_namespaces_own_head(fake: _PG) -> None:
    mid = str(uuid.uuid4())
    assert await pg_memory.head_by_id(mid, scope=OWN_USER, org="o", namespace="n") is None
    sql, _ = fake.only()
    assert " ORDER BY version DESC, namespace LIMIT 1) c " in sql


# Fails when the read of a conflict's target and its peers orders the heads of an id under
# the namespace and its derived shadow by version alone, in the target's pick or in the pick
# of one head an id: at one version Postgres may answer either, where `head_by_id` answers
# the namespace's own.
@pytest.mark.asyncio
async def test_revision_heads_give_a_version_tie_to_the_namespaces_own_head(fake: _PG) -> None:
    mid = str(uuid.uuid4())
    assert await pg_memory.revision_heads("o", "n", mid, peer_id=None, scope=OWN_USER) == []
    sql, _ = fake.only()
    flat = " ".join(sql.split())
    assert " ORDER BY version DESC, namespace LIMIT 1 ), wanted AS (" in flat
    assert " ORDER BY memory_id, version DESC, namespace ) c ORDER BY c.memory_id = $1 " in flat


@pytest.mark.asyncio
async def test_an_id_read_for_a_key_matches_both_the_key_and_the_callers_scope(fake: _PG) -> None:
    mid = str(uuid.uuid4())
    key = ("bot", "u", "session-1", "runbook")
    assert (
        await pg_memory.head_by_id(mid, scope=OWN_USER, org="o", namespace="n", at_key=key) is None
    )
    sql, args = fake.only()
    assert args == (uuid.UUID(mid), "o", ["n"], "n", *key, "u")
    for i, column in enumerate(
        ("namespace", "agent", "user_id", "session_id", "memory_key"), start=4
    ):
        assert f"{column} = ${i}" in sql
    assert "memory_id = $1" in sql and "tombstoned_at" in sql
    assert (
        await pg_memory.head_by_id(
            mid, scope=OWN_USER, org="o", namespace="n", at_key=("bot", "u", "-", NUL)
        )
        is None
    )
    assert len(fake.calls) == 1


def _whole_head(mid: str) -> dict[str, Any]:
    """A head with every column a `MemoryRow` needs."""
    return _head(
        memory_id=mid,
        memory_type="semantic",
        value="v",
        confidence=1.0,
        pinned=False,
        created_at=datetime(2026, 1, 1),
    )


@pytest.mark.asyncio
async def test_heads_of_ids_reads_every_head_of_every_id_in_one_statement(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of every head of many ids keeps one head per id, as
    `heads_by_ids` does, or reads a deleted head without `include_tombstoned`."""
    from server.memory.store import reads

    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert await pg_memory.heads_of_ids(NUL, "n", [a]) == []
    assert fake.calls == []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    fake.rows = [
        {"memory_id": uuid.UUID(a), **_record(_whole_head(a))},
        {"memory_id": uuid.UUID(a), **_record({**_whole_head(a), "agent": "b"})},
    ]
    heads = await reads.heads_of_ids_for_write("o", "n", [a.upper(), b, "not-a-uuid"])
    assert list(heads) == [a.upper()] and len(heads[a.upper()]) == 2
    sql, args = fake.only()
    assert args == ([uuid.UUID(x) for x in sorted([a, b])], "o", "n")
    assert "DISTINCT ON" not in sql and "tombstoned_at' IS NULL" in sql
    assert "WHERE memory_id = ANY($1::uuid[]) AND org = $2 AND namespace = $3" in sql
    fake.calls.clear()
    await pg_memory.heads_of_ids("o", "n", [a], include_tombstoned=True)
    sql, _ = fake.only()
    assert "tombstoned_at' IS NULL" not in sql


@pytest.mark.asyncio
async def test_heads_by_ids_reads_every_id_in_one_statement(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.store import reads

    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert await pg_memory.heads_by_ids(NUL, "n", [a]) == {}
    assert await pg_memory.heads_by_ids("o", NUL, [a]) == {}
    assert fake.calls == []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    fake.rows = [{"memory_id": uuid.UUID(a), **_record(_whole_head(a))}]
    heads = await reads.heads_by_ids("o", "n", [a.upper(), b, "not-a-uuid", a])
    assert list(heads) == [a.upper(), a] and heads[a.upper()] is heads[a]
    assert heads[a].memory_id == a
    sql, args = fake.only()
    # The names of the request's label scope: with no loader, the namespace alone.
    assert args == ([uuid.UUID(x) for x in sorted([a, b])], "o", ["n"])
    # Every key's head of the ids, each judged on its own: a person's kept version keeps
    # the memory's id beside the shared version, under another key of the same name.
    assert "DISTINCT ON" not in sql
    assert "WHERE memory_id = ANY($1::uuid[]) AND org = $2 AND namespace = ANY($3::text[])" in sql
    assert "tombstoned_at' IS NULL" in sql and "expires_at" not in sql
    fake.calls.clear()
    written = await reads.heads_by_ids_for_write("o", "n", [a])
    assert list(written) == [a]
    sql, args = fake.only()
    assert args == ([uuid.UUID(a)], "o", "n")
    assert "DISTINCT ON (memory_id)" in sql and "ORDER BY memory_id, version DESC" in sql
    assert "WHERE memory_id = ANY($1::uuid[]) AND org = $2 AND namespace = $3" in sql


def _reading_shadow(monkeypatch: pytest.MonkeyPatch, *sets: int) -> str:
    """Postgres holds live memory, and the request's label scope reads `sets` of each
    target's derived shadow. The shadow of `n`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow_of(t): sets for t in targets or ()})

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    return shadow_of("n")


@pytest.mark.asyncio
async def test_heads_by_ids_serve_a_head_of_the_shadow_the_scope_reads(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read by id finds a head in the namespace alone, so a memory a labelled
    write stored in the derived shadow reads as absent to a request that reads it, or when
    it serves a head of the shadow whose label set the request does not read."""
    shadow = _reading_shadow(monkeypatch, 7)
    shown, hidden = sorted(str(uuid.uuid4()) for _ in range(2))
    fake.rows = [
        _record({**_whole_head(mid), "namespace": shadow, "label_set_id": label})
        for mid, label in ((shown, 7), (hidden, 8))
    ]
    heads = await reads.heads_by_ids("o", "n", [shown, hidden])
    assert {mid: head.namespace for mid, head in heads.items()} == {shown: shadow}
    _, args = fake.only()
    assert args == ([uuid.UUID(shown), uuid.UUID(hidden)], "o", ["n", shadow])


@pytest.mark.asyncio
async def test_shared_heads_by_ids_leave_out_a_kept_version(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read change requests judge a memory by returns a person's kept
    version, stored in the shadow under the memory's id beside the shared version, which a
    read that serves the person gives them as the newer; or when it reads under anything
    but both names of the namespace's key."""
    shadow = _reading_shadow(monkeypatch, 7)
    mid = str(uuid.uuid4())
    kept = {
        **_whole_head(mid),
        "namespace": shadow,
        "user_id": "ann@acme.com",
        "label_set_id": 7,
        "input_namespaces": ["n", label_scope.kept_entry("ann@acme.com")],
        "version": 2,
    }
    fake.rows = [_record(_whole_head(mid)), _record(kept)]
    found = await reads.settling_heads_by_ids("o", "n", [mid])
    assert [(h.namespace, h.version) for h in found[mid]] == [("n", 1)]
    _, args = fake.only()
    assert args == ([uuid.UUID(mid)], "o", ["n", shadow])
    fake.calls.clear()
    served = await reads.heads_by_ids("o", "n", [mid])
    assert (served[mid].namespace, served[mid].version) == (shadow, 2)


@pytest.mark.asyncio
async def test_a_writes_read_of_the_shared_head_leaves_out_a_kept_version(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write's read of the shared head (`heads_by_ids_for_write` with
    `shared`) lets the pick of an id's newest head take a person's kept version, or when
    the read without it leaves one out."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    shadow, mid = shadow_of("n"), str(uuid.uuid4())
    await reads.heads_by_ids_for_write("o", shadow, [mid], shared=True)
    sql, args = fake.only()
    assert args == (
        [uuid.UUID(mid)],
        "o",
        shadow,
        label_scope.PERSON_ENTRY_PREFIX,
        label_scope.KEPT_SUFFIX,
        len(label_scope.KEPT_SUFFIX),
    )
    kept = (
        "AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text(row->'input_namespaces') "
        "AS e(entry) WHERE starts_with(e.entry, $4) AND right(e.entry, $6) = $5)"
        " ORDER BY memory_id, version DESC"
    )
    assert kept in sql and sql.index("DISTINCT ON (memory_id)") < sql.index(kept)
    fake.calls.clear()
    await reads.heads_by_ids_for_write("o", shadow, [mid])
    sql, args = fake.only()
    assert args == ([uuid.UUID(mid)], "o", shadow) and "input_namespaces" not in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("sets", [(7,), ()], ids=["unread-set", "unread-shadow"])
async def test_a_hidden_head_of_the_shadow_reads_as_an_absent_id(
    fake: _PG, monkeypatch: pytest.MonkeyPatch, sets: tuple[int, ...]
) -> None:
    """A head of the shadow whose set the request does not read, or of a shadow it reads
    no set of, sends the statement an absent id sends and answers as it does."""
    shadow = _reading_shadow(monkeypatch, *sets)
    hidden = str(uuid.uuid4())
    fake.rows = [_record({**_whole_head(hidden), "namespace": shadow, "label_set_id": 8})]
    assert await reads.heads_by_ids("o", "n", [hidden]) == {}
    held = fake.only()
    fake.rows, fake.calls = [], []
    assert await reads.heads_by_ids("o", "n", [hidden]) == {}
    assert fake.only() == held


@pytest.mark.asyncio
async def test_head_keys_by_ids_fold_every_key_an_id_has_a_head_at(fake: _PG) -> None:
    """Every key of each id, tombstoned and expired heads included, as a delete by
    (namespace, id) takes them: no pick of one head per id, which would hide a second key
    of the same id."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert await pg_memory.head_keys_by_ids(NUL, "n", [a]) == {}
    assert await pg_memory.head_keys_by_ids("o", NUL, [a]) == {}
    assert await pg_memory.head_keys_by_ids("o", "n", []) == {}
    assert fake.calls == []
    fake.rows = [
        {"memory_id": uuid.UUID(a), "memory_key": "k1"},
        {"memory_id": uuid.UUID(a), "memory_key": "k2"},
        {"memory_id": uuid.UUID(b), "memory_key": "k1"},
    ]
    assert await pg_memory.head_keys_by_ids("o", "n", [a, b]) == {a: {"k1", "k2"}, b: {"k1"}}
    sql, args = fake.only()
    assert args == ("o", [uuid.UUID(a), uuid.UUID(b)], "n")
    assert sql == (
        "SELECT memory_id, memory_key FROM loom.memory_current "
        "WHERE org = $1 AND memory_id = ANY($2::uuid[]) AND namespace = $3"
    )


@pytest.mark.asyncio
async def test_successor_heads_filter_every_namespace_before_a_live_head_is_picked(
    fake: _PG,
) -> None:
    """Of an id held under two keys, the live head is picked before a deleted one, newer
    or not: the scope and the label condition run before DISTINCT ON picks."""
    a = str(uuid.uuid4())
    fake.rows = [{"namespace": "m", "memory_id": uuid.UUID(a), "memory_key": "k", "live": True}]
    found = await pg_memory.successor_heads("o", ["n", NUL, "m"], [a], scope=OWN_SESSION)
    assert found == {("m", a): ("k", True)}
    sql, args = fake.only()
    assert args == ([uuid.UUID(a)], "o", ["m", "n"], "u", "s")
    assert sql == (
        "SELECT DISTINCT ON (namespace, memory_id) namespace, memory_id, memory_key, "
        "row->>'tombstoned_at' IS NULL AS live "
        "FROM loom.memory_current c WHERE memory_id = ANY($1::uuid[]) AND org = $2 "
        "AND (namespace = ANY($3::text[])) AND user_id = $4 AND session_id = $5 "
        "ORDER BY namespace, memory_id, row->>'tombstoned_at' IS NOT NULL, version DESC"
    )


@pytest.mark.asyncio
async def test_successor_heads_read_a_deleted_head_and_say_whether_it_is_live(fake: _PG) -> None:
    """A superseded row's successor is read deleted or not, inside the scope, so a reply
    can name a deleted successor's id to a caller who may read it."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    fake.rows = [
        {"namespace": "m", "memory_id": uuid.UUID(a), "memory_key": "k", "live": True},
        {"namespace": "m", "memory_id": uuid.UUID(b), "memory_key": "j", "live": False},
    ]
    found = await pg_memory.successor_heads("o", ["m"], [a, b], scope=OWN_SESSION)
    assert found == {("m", a): ("k", True), ("m", b): ("j", False)}
    sql, args = fake.only()
    assert args == ([uuid.UUID(a), uuid.UUID(b)], "o", ["m"], "u", "s")
    assert "row->>'tombstoned_at' IS NULL AS live FROM" in sql
    assert "AND user_id = $4 AND session_id = $5 ORDER BY" in sql


@pytest.mark.asyncio
async def test_successor_ids_read_the_superseded_heads_in_scope(fake: _PG) -> None:
    a = str(uuid.uuid4())
    fake.rows = [{"namespace": "m", "memory_id": uuid.UUID(a), "superseded_by": _MID}]
    found = await pg_memory.successor_ids("o", ["n", "m"], [a], scope=OWN_SESSION)
    assert found == {("m", a): _MID}
    sql, args = fake.only()
    assert args == ([uuid.UUID(a)], "o", ["m", "n"], "u", "s")
    assert "AND user_id = $4 AND session_id = $5" in sql
    assert "IS NULL AND row->>'status' = 'superseded' ORDER BY" in sql


@pytest.mark.asyncio
async def test_active_heads_by_ids_pick_among_the_active_copies(fake: _PG) -> None:
    a = str(uuid.uuid4())
    fake.rows = [_record(_whole_head(a))]
    heads = await pg_memory.active_heads_by_ids("o", ["n"], [a], scope=WHOLE_NAMESPACE)
    assert [(h["memory_id"], h["created_at"]) for h in heads] == [(a, datetime(2026, 1, 1))]
    sql, args = fake.only()
    assert args == ([uuid.UUID(a)], "o", ["n"])
    head = pg_memory.HEAD_COLUMNS
    assert sql.startswith(f"SELECT DISTINCT ON (namespace, memory_id) {head} FROM")
    assert "IS NULL AND coalesce(row->>'status', 'active') = 'active' ORDER BY" in sql
    # No usage counters: a canonical serves none (the head columns join a key to its wrap).
    assert "JOIN" not in sql.removeprefix(f"SELECT DISTINCT ON (namespace, memory_id) {head}")


@pytest.mark.asyncio
@pytest.mark.parametrize(("newer", "served"), [("n", "n"), ("n~derived", "n~derived"), ("", "n")])
async def test_source_heads_by_ids_filter_before_the_pick_and_keep_the_newer_name(
    fake: _PG, monkeypatch: pytest.MonkeyPatch, newer: str, served: str
) -> None:
    """The source memories `memory.evidence` serves for a derived row are read in one
    statement: the newest head of each id under the target and its shadow inside the read
    scope and the label scope, with no requested version, the deleted and `high` heads left
    out before the pick, whatever the expiry; an id held under both names answers with its
    newer head, whichever name holds it, and at one version (`newer` '') with the target's.
    Fails when a `high` or deleted head hides an older one, when an open publication
    request's version is let in, when an expired head is left out, or when the older head
    of an id held in the target and the shadow answers, or the shadow's at one version:
    the pick leans on no row order, and the fake returns the shadow's first."""
    from server.core import label_scope

    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    scope = LabelScope(
        targets=("n",),
        org="o",
        shadows={"n~derived": (9,)},
        requested={"n~derived": (label_scope.RequestedRow(b, 4, "c" * 64, "n"),)},
    )

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert targets == ("n",)
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    fake.rows = [
        _record(
            _head(
                namespace="n~derived",
                memory_id=a,
                version=3 if newer == "n~derived" else 2,
                value="in n~derived",
                label_set_id=9,
                created_at=datetime(2026, 1, 1),
            )
        ),
        _record(_head(memory_id=b, version=1, value="b", created_at=datetime(2026, 1, 1))),
        _record(
            _head(
                memory_id=a,
                version=3 if newer == "n" else 2,
                value="in n",
                created_at=datetime(2026, 1, 2),
            )
        ),
    ]
    heads = await pg_memory.source_heads_by_ids("o", "n", [a, b], scope=OWN_SESSION)
    assert [(h["namespace"], h["memory_id"], h["value"]) for h in heads] == [
        (served, a, f"in {served}"),
        ("n", b, "b"),
    ]
    sql, args = fake.only()
    assert args[:2] == ([uuid.UUID(a), uuid.UUID(b)], "o")
    assert sql.startswith(f"SELECT DISTINCT ON (namespace, memory_id) {pg_memory.HEAD_COLUMNS}")
    assert sql.endswith(
        "AND row->>'tombstoned_at' IS NULL AND row->>'sensitivity' IS DISTINCT FROM 'high' "
        "ORDER BY namespace, memory_id, version DESC"
    )
    assert "user_id = $" in sql and "session_id = $" in sql and [9] in args
    assert "unnest(" not in sql and "expires_at" not in sql
    assert await pg_memory.source_heads_by_ids("o", NUL, [a], scope=OWN_SESSION) == []
    assert await pg_memory.source_heads_by_ids("o", "n", [], scope=OWN_SESSION) == []
    assert len(fake.calls) == 1


@pytest.mark.asyncio
async def test_heads_by_ids_in_scope_send_nothing_they_cannot_store(fake: _PG) -> None:
    mid = str(uuid.uuid4())
    assert await pg_memory.successor_heads(NUL, ["n"], [mid], scope=WHOLE_NAMESPACE) == {}
    assert await pg_memory.successor_heads("o", [NUL], [mid], scope=WHOLE_NAMESPACE) == {}
    assert await pg_memory.active_heads_by_ids("o", ["n"], [], scope=WHOLE_NAMESPACE) == []
    assert await pg_memory.high_entities_by_ids(NUL, "n", [mid]) == {}
    assert await pg_memory.head_sensitivities([("o", "n", "a", "u", "s", NUL)]) == {}
    assert (
        await pg_memory.superseded_heads("o", [RowKey("n", NUL, "u", "s", "k")], scope=OWN_USER)
        == []
    )
    assert fake.calls == []


@pytest.mark.asyncio
async def test_superseded_heads_read_each_row_on_its_exact_key(fake: _PG) -> None:
    fake.rows = [
        {**dict(zip(RowKey._fields, _DUP_ROWS[0], strict=True)), "superseded_by": _MID,
         "superseded_at": "2026-03-01T12:00:00"},
    ]  # fmt: skip
    found = await pg_memory.superseded_heads("o", _DUP_ROWS, scope=OWN_USER)
    assert [(h["memory_key"], h["superseded_at"]) for h in found] == [
        ("k2", datetime(2026, 3, 1, 12))
    ]
    sql, args = fake.only()
    assert list(zip(*args[:6], strict=True)) == [("o", *r) for r in sorted(set(_DUP_ROWS))]
    assert pg_memory._EXACT_KEYS in sql
    assert sql.endswith(
        "WHERE c.row->>'tombstoned_at' IS NULL AND c.row->>'status' = 'superseded'"
        " AND (c.namespace = ANY($7::text[])) AND user_id = $8"
    )


@pytest.mark.asyncio
async def test_high_entities_by_ids_keep_a_deleted_high_head(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.asynccontextmanager
    async def durable_transaction() -> AsyncIterator[_PG]:
        yield fake

    monkeypatch.setattr(pg, "durable_transaction", durable_transaction)
    a = str(uuid.uuid4())
    fake.rows = [{"memory_id": uuid.UUID(a), "content": _sealed(), "content_key": CONTENT_KEY}]
    assert await pg_memory.high_entities_by_ids("o", "n", [a]) == {a: []}
    sql, args = fake.only()
    assert args == ([uuid.UUID(a)], "o", "n")
    # Picked among the 'high' copies, with no tombstone filter, as ClickHouse reads it.
    assert "AND row->>'sensitivity' = 'high' ORDER BY memory_id, version DESC" in sql
    assert "tombstoned_at" not in sql


@pytest.mark.asyncio
async def test_live_versions_by_ids_reads_the_scoped_live_heads(fake: _PG) -> None:
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    fake.rows = [
        {"memory_id": uuid.UUID(a), "version": 7, "expired": False},
        {"memory_id": uuid.UUID(b), "version": 4, "expired": True},
    ]
    found = await pg_memory.live_versions_by_ids("o", "n", [a, b], scope=OWN_SESSION)
    # A head past its expiry is absent, as a read by id serves it to nobody.
    assert found == {a: 7}
    sql, args = fake.only()
    # The expiry alone decides, whatever the head's level.
    assert f"memory_id, version, {pg_memory._EXPIRED} AS expired FROM" in sql
    assert args == ([uuid.UUID(a), uuid.UUID(b)], "o", ["n"], "u", "s")
    assert "SELECT DISTINCT ON (memory_id) memory_id, version," in sql
    assert "WHERE memory_id = ANY($1::uuid[]) AND org = $2 AND (namespace = ANY($3::text[]))" in sql
    assert "AND user_id = $4 AND session_id = $5" in sql
    assert "tombstoned_at' IS NULL" in sql
    # The head `head_by_id` picks: at one version of the namespace's head and its derived
    # shadow's, the namespace's own. Ordered by version alone, the other's could answer
    # for an expired head.
    assert sql.endswith(" ORDER BY memory_id, version DESC, namespace")
    assert "JOIN" not in sql  # only the version is read: no counter row


@pytest.mark.asyncio
async def test_live_versions_by_ids_sends_nothing_it_cannot_store(fake: _PG) -> None:
    mid = str(uuid.uuid4())
    assert await pg_memory.live_versions_by_ids("o", "n", [], scope=WHOLE_NAMESPACE) == {}
    assert await pg_memory.live_versions_by_ids(NUL, "n", [mid], scope=WHOLE_NAMESPACE) == {}
    assert await pg_memory.live_versions_by_ids("o", NUL, [mid], scope=WHOLE_NAMESPACE) == {}
    assert fake.calls == []


@pytest.mark.asyncio
async def test_erased_ids_skip_what_cannot_be_stored(fake: _PG) -> None:
    mid = uuid.uuid4()
    assert await pg_memory.erased_ids("o", NUL, [str(mid)]) == set()
    assert await pg_memory.erased_ids("o", "n", []) == set()
    assert fake.calls == []
    fake.rows = [{"memory_id": mid}]
    assert await pg_memory.erased_ids("o", "n", [str(mid)]) == {str(mid)}


@pytest.mark.asyncio
async def test_the_namespaces_of_an_id_are_read_only_for_a_real_id(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the namespaces of an id come from its live heads: a
    deleted head names none, a rejected or redacted one still does."""
    from server.memory.store import reads

    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await reads.namespaces_of_id("o", "not-a-uuid", strong=False) == []
    assert await reads.namespaces_of_id(NUL, str(uuid.uuid4()), strong=False) == []
    assert fake.calls == []
    mid = uuid.uuid4()
    fake.rows = [
        _id_head("n2", mid),
        _id_head("n1", mid),
        _id_head("n1", mid),  # a second key of n1
        _id_head("n3", mid, deleted_at="2026-02-03T04:05:06"),
        _id_head("n4", mid, head_status="rejected", redacted=True),
    ]
    assert await reads.namespaces_of_id("o", str(mid), strong=False) == ["n1", "n2", "n4"]
    sql, args = fake.only()
    assert args == ("o", [mid])
    assert "FROM loom.memory_current WHERE org = $1 AND memory_id = ANY($2::uuid[])" in sql
    # A scope that leaves nothing out reads no label column.
    assert pg_memory._LABEL_FIELDS not in sql


def _id_head(namespace: str, memory_id: uuid.UUID, **over: Any) -> dict[str, Any]:
    """One row of the head statement of `pg_memory.live_heads`."""
    row = {
        "namespace": namespace,
        "memory_id": memory_id,
        "deleted_at": None,
        "head_status": "active",
        "redacted": False,
        "reach_removed": [],
        "label_set_id": 0,
    }
    return {**row, **over}


@pytest.mark.asyncio
async def test_live_heads_reads_only_real_ids_and_storable_names(fake: _PG) -> None:
    """An id that is no UUID is dropped before the statement; an org or a namespace
    Postgres cannot store, and no id at all, answer nothing with no statement. The
    tombstone time is the ISO text the row holds, to the second."""
    from server.memory.store import LIVE_HEADS_IDS_MAX, IdHead

    a, b = sorted([uuid.uuid4(), uuid.uuid4()])
    assert await pg_memory.live_heads("o", [], _ORG_WIDE) == []
    assert await pg_memory.live_heads("o", ["not-a-uuid"], _ORG_WIDE) == []
    assert await pg_memory.live_heads(NUL, [str(a)], _ORG_WIDE) == []
    assert await pg_memory.live_heads("o", [str(a)], LabelScope(targets=(NUL,))) == []
    # no namespace, not every one
    assert await pg_memory.live_heads("o", [str(a)], LabelScope(targets=())) == []
    with pytest.raises(ValueError, match="at most 1000 ids"):
        await pg_memory.live_heads("o", [str(a)] * (LIVE_HEADS_IDS_MAX + 1), _ORG_WIDE)
    assert fake.calls == []

    fake.rows = [
        _id_head("n", a, deleted_at="2026-02-03T04:05:06"),
        _id_head("n", b, head_status="rejected", redacted=True),
    ]
    asked = [str(b), "not-a-uuid", str(a).upper(), str(a)]
    heads = await pg_memory.live_heads("o", asked, _ORG_WIDE)
    assert heads == [
        IdHead("n", str(a), datetime(2026, 2, 3, 4, 5, 6), "active", False),
        IdHead("n", str(b), None, "rejected", True),
    ]
    sql, args = fake.only()
    assert args == ("o", [a, b])
    assert "namespace = ANY" not in sql and pg_memory._LABEL_FIELDS not in sql
    # An org-wide scope that leaves rows out reads each head's label columns.
    fake.calls.clear()
    await pg_memory.live_heads("o", asked, replace(_ORG_WIDE, summary_unread=True))
    sql, _args = fake.only()
    assert "namespace = ANY" not in sql and pg_memory._LABEL_FIELDS in sql
    assert sql.endswith("ORDER BY namespace, memory_id")
    assert "row->>'tombstoned_at' AS deleted_at" in sql
    assert "coalesce(row->>'status', 'active') AS head_status" in sql
    assert "row->>'redacted_at' IS NOT NULL AS redacted" in sql

    fake.calls.clear()
    await pg_memory.live_heads("o", [str(a)], LabelScope(targets=("n1", NUL, "n2")))
    sql, args = fake.only()
    assert args == ("o", [a], ["n1", "n2"])
    # The scope filters the heads itself, so none carries its label columns.
    assert "WHERE org = $1 AND (namespace = ANY($3::text[])) AND memory_id" in sql
    assert pg_memory._LABEL_FIELDS not in sql


@pytest.mark.asyncio
async def test_live_heads_read_the_readers_own_heads_of_a_set_a_limit_refuses(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow set whose items' lists admit the reader and a collection limit refuses is
    read on the reader's own rows (`LabelScope.own_only`): the statement binds the reader
    as its heads' writer, and its heads are answered as read, as on ClickHouse
    (`test_namespaces_of_id`)."""
    from server.core import label_scope
    from server.memory.store import IdHead

    shadow, mid = "n~derived", uuid.uuid4()
    scope = LabelScope(
        targets=("n",), org="o", own_only={shadow: frozenset({13})}, own_actor="sa:x"
    )

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(label_scope, "_loader", load)
    fake.rows = [_id_head(shadow, mid, label_set_id=13)]
    heads = await reads.live_heads("o", [str(mid)], ["n"], strong=False)
    assert heads == [IdHead(shadow, str(mid), None, "active", False, label_set_id=13)]
    sql, args = fake.only()
    assert [13] in args and "sa:x" in args and "row->>'actor' = $" in sql


@pytest.mark.asyncio
async def test_key_heads_across_sessions_read_each_key_once(fake: _PG) -> None:
    """Each key is read once, under the identity the scope binds, with its head's writer as
    `head_actor`, the column `memory_import._labelled_head` judges a head's own rows by:
    a head read without it is no writer's own row, and a re-run of `memory.import` writes
    its entry again over the writer's own row of a set it reads on its own rows alone."""
    assert (
        await pg_memory.key_heads_across_sessions("o", "n", "a", "u", [NUL], scope=OWN_USER) == []
    )
    assert fake.calls == []
    fake.rows = [{"memory_key": "k", "deleted": False}]
    rows = await pg_memory.key_heads_across_sessions(
        "o", "n", "a", "u", ["k", "k"], scope=OWN_SESSION
    )
    assert rows == [{"memory_key": "k", "deleted": False}]
    sql, args = fake.only()
    assert args[4] == ["k"] and "user_id = $6 AND session_id = $7" in sql
    assert "(row->>'valid_to')::timestamp AS head_valid_to" in sql
    assert "coalesce(row->>'actor', '') AS head_actor" in sql


@pytest.mark.asyncio
async def test_live_key_heads_keep_one_status_in_the_statement(fake: _PG) -> None:
    """A same-key read that wants one status binds it, so Postgres returns no head of
    another; a row stored without a status is an active one. With no status named the
    statement filters none."""
    await pg_memory.live_key_heads("o", "n", ["k2", "k1"], scope=OWN_SESSION, status="proposed")
    sql, args = fake.only()
    assert args == ("o", "n", ["k1", "k2"], "proposed", "u", "s")
    assert "coalesce(row->>'status', 'active') = $4" in sql
    fake.calls.clear()
    await pg_memory.live_key_heads("o", "n", ["k"], scope=WHOLE_NAMESPACE)
    sql, args = fake.only()
    assert args == ("o", "n", ["k"]) and "status" not in sql


async def test_the_pinned_heads_of_a_key_are_read_under_both_names_in_one_statement(
    fake: _PG,
) -> None:
    """Fails when the pin guard's read of the Postgres heads names the target alone, or
    sends a statement per name: a labelled write's holders include the pinned heads of
    its own label set in the shadow, and no head of another set is read. The names are a
    term of their own beside the condition (`label_scope.pg_namespaces_with_key`), so each
    key is a lookup per name."""
    fake.rows = [_record(_head(namespace="n~derived", pinned=True, label_set_id=7))]
    guarded = LabelScope(targets=("n",), shadows={"n~derived": (7,)})
    (head,) = await pg_memory.pinned_key_heads("o", guarded, ["k2", "k1", NUL])
    assert (head["namespace"], head["label_set_id"]) == ("n~derived", 7)
    sql, args = fake.only()
    assert args == ("o", ["k1", "k2"], ["n"], "n~derived", [7], ["n", "n~derived"])
    assert "(namespace = ANY($6::text[]) AND (namespace = ANY($3::text[]) OR" in sql
    assert "OR (namespace = $4::text AND" in sql
    assert "(row->>'pinned')::boolean" in sql and "tombstoned_at' IS NULL" in sql
    fake.calls.clear()
    assert await pg_memory.pinned_key_heads("o", guarded, [NUL]) == []
    assert fake.calls == []


async def test_the_proposal_guard_reads_both_names_through_the_label_scope(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proposal guard's one statement: whether any identity's live head of the key in
    an accepted status is one the request reads, under the target or a shadow label set it
    may read, without a removal it does not hold. A key Postgres cannot store is held by no
    head, and nothing is sent."""
    from server.core import label_scope, naming
    from server.core.label_scope import LabelScope
    from server.memory.domain.temporal_sql import LIVE_STATUSES

    shadow = naming.shadow_of("n")

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"n": ("r9#0",)}, shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    fake.rows = [{"exists": True}]
    assert await pg_memory.holds_readable_fact("o", "n", "k") is True
    sql, args = fake.only()
    assert sql.startswith("SELECT EXISTS (SELECT 1 FROM loom.memory_current WHERE org = $1")
    assert args == ("o", "k", list(LIVE_STATUSES), ["n"], shadow, [7], ["r9#0"])
    assert "user_id" not in sql
    fake.rows, fake.calls = [{"exists": False}], []
    assert await pg_memory.holds_readable_fact("o", "n", "k") is False
    fake.calls.clear()
    assert await pg_memory.holds_readable_fact("o", "n", NUL) is False
    assert fake.calls == []


async def test_live_sibling_heads_bind_the_suffix_and_each_base_once(fake: _PG) -> None:
    """The held-key read's sibling leg: the suffix and the sorted base keys bound, the
    heads of every identity read without their rows, and a base Postgres cannot store
    never sent."""
    await pg_memory.live_sibling_heads("o", "n", ["b2", "b1", NUL, "b1"], r"_r[0-9a-f]{6}$")
    sql, args = fake.only()
    assert args == ("o", "n", r"_r[0-9a-f]{6}$", ["b1", "b2"])
    assert "memory_key ~ $3 AND regexp_replace(memory_key, $3, '') = ANY($4::text[])" in sql
    assert "user_id" not in sql and "c.row" not in sql
    fake.calls.clear()
    assert await pg_memory.live_sibling_heads("o", "n", [NUL], "x") == []
    assert fake.calls == []


# The bounds of a pick that reads every agent, user, session and run.
_EVERY_ROW: dict[str, Any] = {
    "agent": None,
    "user_id": None,
    "session_id": None,
    "session_ids": [],
    "run_id": None,
}


async def test_newest_live_ids_bind_each_pair_once_and_never_an_unstorable_one(fake: _PG) -> None:
    """One statement over the exact pairs, inside the scope; that it picks the newest live
    head through the live-head index is proven against a real Postgres."""
    every = _EVERY_ROW
    assert await pg_memory.newest_live_ids("o", [("n", NUL)], scope=WHOLE_NAMESPACE, **every) == []
    assert await pg_memory.newest_live_ids(NUL, [("n", "k")], scope=WHOLE_NAMESPACE, **every) == []
    assert fake.calls == []
    fake.rows = [{"memory_id": "m", "namespace": "n", "memory_key": "k"}]
    rows = await pg_memory.newest_live_ids(
        "o", [("n", "k"), ("n", "k"), ("n", NUL)], scope=OWN_SESSION, **every
    )
    assert rows == [{"memory_id": "m", "namespace": "n", "memory_key": "k"}]
    sql, args = fake.only()
    assert args[:3] == ("o", ["n"], ["k"]) and "user_id = $4 AND session_id = $5" in sql


async def test_newest_live_ids_pick_inside_the_readers_label_condition(fake: _PG) -> None:
    """With the reader's label condition, the pick of each pair's head takes it as the point
    lookup renders it (`loom.memory`), its values bound after the pairs; without one, the
    statement holds no label term. That a hidden head is skipped is proven on ClickHouse
    (`test_served_reads_sql`), whose condition is the same rule."""
    shadow = "n~derived"
    label = LabelScope(targets=("n",), shadows={shadow: (8,)})
    asked: dict[str, Any] = {"scope": WHOLE_NAMESPACE, **_EVERY_ROW}
    await pg_memory.newest_live_ids("o", [(shadow, "k")], label=label, **asked)
    sql, args = fake.only()
    assert args[:3] == ("o", [shadow], ["k"]) and shadow in args[3:] and "label_set_id" in sql
    fake.calls.clear()
    await pg_memory.newest_live_ids("o", [(shadow, "k")], **asked)
    sql, args = fake.only()
    assert len(args) == 3 and "label_set_id" not in sql


@pytest.mark.asyncio
async def test_head_versions_answer_by_identity_and_never_bind_an_unstorable_key(
    fake: _PG,
) -> None:
    """Each head's version comes back keyed by identity; a key Postgres cannot store is
    never sent. That a deleted head is read too is proven against a real Postgres."""
    fake.rows = [_head(version=7)]
    assert await pg_memory.head_versions(
        [("o", "n", "a", "u", "s", "k"), ("o", "n", "a", "u", "s", NUL)]
    ) == {("o", "n", "a", "u", "s", "k"): 7}
    _, args = fake.only()
    assert args[5] == ["k"]
    fake.calls.clear()
    assert await pg_memory.head_versions([("o", "n", "a", "u", "s", NUL)]) == {}
    assert fake.calls == []


@pytest.mark.asyncio
async def test_consolidated_heads_read_every_label_column_a_head_is_judged_by(
    fake: _PG,
) -> None:
    """Fails when a summary's entries are left out: in a capped shadow a head is judged by
    the entries its request holds (`label_scope.admits`), so a summary the caller reads
    would be judged unread."""
    await pg_memory.consolidated_heads("o", ["n", "n~derived"], "k")
    sql, args = fake.only()
    for column in ("input_namespaces", "reach_removed", "label_set_id"):
        assert f"'{column}'" in sql and f" AS {column}" in sql, column
    assert args == ("o", ["n", "n~derived"], "src:k")


@pytest.mark.asyncio
async def test_heads_by_keys_key_each_head_by_identity(fake: _PG) -> None:
    """Each head comes back decoded and keyed by identity; that a deleted head is left
    out unless asked is proven against a real Postgres."""
    created = datetime(2026, 1, 1, 12)
    fake.rows = [_record(_head(version=3, created_at=created))]
    heads = await pg_memory.heads_by_keys(
        [("o", "n", "a", "u", "s", "k"), ("o", "n", "a", "u", "s", NUL)]
    )
    assert heads[("o", "n", "a", "u", "s", "k")]["created_at"] == created
    _, args = fake.only()
    assert args[5] == ["k"]  # a key Postgres cannot store is never sent


@pytest.mark.asyncio
async def test_the_pair_check_reads_both_keys_heads_and_never_unstorable_text(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That it answers as ClickHouse's statement does is proven against a real Postgres."""

    @contextlib.asynccontextmanager
    async def durable_transaction() -> AsyncIterator[_PG]:
        yield fake

    monkeypatch.setattr(pg, "durable_transaction", durable_transaction)
    one, two = "1" * 64, "2" * 64
    assert not await pg_memory.pair_still_held("o", "n", "a", one, "b", two)
    fake.calls.clear()
    fake.rows = [{"?column?": 1}]
    assert await pg_memory.pair_still_held("o", "n", "a", one, "b", two)
    sql, args = fake.only()
    assert args == ("o", "n", "a", "b", one, two)
    assert "FROM loom.memory_current WHERE org = $1 AND namespace = $2" in sql
    assert "GROUP BY agent, user_id, session_id" in sql
    assert "AND content_sha256 IN ($5, $6)" in sql  # no other head's row is read
    fake.calls.clear()
    assert not await pg_memory.pair_still_held("o", "n", NUL, one, "b", two)
    assert fake.calls == []


@pytest.mark.asyncio
async def test_the_usage_fold_skips_an_org_or_namespace_postgres_cannot_store(fake: _PG) -> None:
    """A NUL or a lone surrogate in a row's org or namespace would fail the whole batch,
    and the fold would stall on it each pass; such a row holds no head, so it is left
    out."""
    mid = str(uuid.uuid4())
    lone = "a\ud800"
    await pg_memory.fold_usage(
        [(NUL, "n", mid, 1, 1, None), ("o", NUL, mid, 1, 1, None), ("o", lone, mid, 1, 1, None)]
    )
    assert fake.calls == []
    fake.status = "INSERT 0 1"
    assert (
        await pg_memory.fold_usage([(NUL, "n", mid, 1, 1, None), ("o", "n", mid, 2, 3, None)]) == 1
    )
    _, args = fake.only()
    assert args[:3] == (["o"], ["n"], [uuid.UUID(mid)])


def test_a_head_read_takes_the_greater_of_each_counter() -> None:
    """Each counter is the greater of the row's and the counter row's; a missing counter
    row or recall time leaves the row's own."""
    early, late = datetime(2026, 1, 1), datetime(2026, 2, 1)
    row = {"evidence_count": 4, "recall_count": 1, "last_recalled_at": early}
    counted = pg_memory._counted(_record(row, 2, 5, late))
    assert (counted["evidence_count"], counted["recall_count"]) == (4, 5)
    assert counted["last_recalled_at"] == late
    assert pg_memory._counted(_record(row, 2, 5, None))["last_recalled_at"] == early
    assert pg_memory._counted(_record(row))["recall_count"] == 1
    never = pg_memory._counted(_record({}, 3, 2, late))
    assert (never["evidence_count"], never["recall_count"], never["last_recalled_at"]) == (
        3,
        2,
        late,
    )


_KEY = ("o", "n", "a", "u", "s", "k")
_MID = str(uuid.uuid4())


def _itself(head: Any) -> Any:
    return head


def _owing_head(heads: Any) -> Any:
    head, _owed = heads[_KEY]
    return head


# Each head read, given the fake, and how to take out the one head the fake answers it with.
_COUNTED_READS = [
    pytest.param(
        lambda _fake: pg_memory.head_by_key(_KEY, scope=WHOLE_NAMESPACE),
        _itself,
        id="head_by_key",
    ),
    pytest.param(
        lambda _fake: pg_memory.head_by_id(_MID, scope=WHOLE_NAMESPACE, org="o", namespace="n"),
        _itself,
        id="head_by_id",
    ),
    pytest.param(
        lambda _fake: pg_memory.heads_by_ids("o", "n", [_MID]), itemgetter(_MID), id="heads_by_ids"
    ),
    pytest.param(
        lambda _fake: pg_memory.heads_of_ids("o", "n", [_MID]), itemgetter(0), id="heads_of_ids"
    ),
    pytest.param(
        lambda _fake: pg_memory.heads_for_identity(_KEY[:5], ["k"], scope=WHOLE_NAMESPACE),
        itemgetter("k"),
        id="heads_for_identity",
    ),
    pytest.param(
        lambda _fake: pg_memory.heads_by_keys([_KEY]), itemgetter(_KEY), id="heads_by_keys"
    ),
    pytest.param(
        lambda fake: pg_memory.heads_on_connection(fake, [_KEY]),
        itemgetter(_KEY),
        id="heads_on_connection",
    ),
    pytest.param(lambda _fake: pg_memory.heads_owing([_KEY]), _owing_head, id="heads_owing"),
    pytest.param(
        lambda _fake: pg_memory.live_heads_in("o", "n"), itemgetter(0), id="live_heads_in"
    ),
    pytest.param(
        lambda _fake: pg_memory.live_heads_of("o", "n", "a", "u", "k"),
        itemgetter(0),
        id="live_heads_of",
    ),
    pytest.param(
        lambda _fake: pg_memory.live_key_heads("o", "n", ["k"], scope=WHOLE_NAMESPACE),
        itemgetter(0),
        id="live_key_heads",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("read", "pick"), _COUNTED_READS)
async def test_each_head_read_serves_the_counter_row(fake: _PG, read: Any, pick: Any) -> None:
    """A head read answers with the counter row's counts, not the stored row's."""
    late = datetime(2026, 2, 1)
    record = _record(_head(memory_id=_MID), 2, 5, late)
    fake.rows = [{**record, "memory_key": "k", "memory_id": uuid.UUID(_MID), "owed": 0}]
    head = pick(await read(fake))
    assert (head["evidence_count"], head["recall_count"], head["last_recalled_at"]) == (2, 5, late)
    # The fake answers any statement, so pin the join as well as the overlay.
    assert any("loom.memory_usage_counters" in sql for sql, _ in fake.calls)


async def test_heads_at_values_reads_the_named_values(fake: _PG) -> None:
    """A graph fence's head read: the (id, hash) pairs in one plain statement, narrowed to
    the one key when given, with only the fields a fence tests; text Postgres cannot store
    reads no head and sends nothing."""
    mid = str(uuid.uuid4())
    fake.rows = [
        {
            "memory_id": uuid.UUID(mid),
            "content_sha256": "h",
            "head": _sealed(status="active"),
            "content_key": CONTENT_KEY,
        }
    ]
    key = ("a", "u", "s", "k")
    (head,) = await pg_memory.heads_at_values("o", "n", [(mid, "h")], key=key)
    assert (head["memory_id"], head["content_sha256"], head["status"]) == (mid, "h", "active")
    assert head["sensitivity"] == "" and head["entities"] == []  # stored sparse: defaults
    assert set(head) == {*pg_memory._FENCE_FIELDS, "memory_id", "content_sha256"}
    sql, args = fake.only()
    assert "memory_current" in sql
    assert args == ("o", "n", [uuid.UUID(mid)], ["h"], *key)
    fake.calls.clear()
    await pg_memory.heads_at_values("o", "n", [(mid, "h")])
    sql, args = fake.only()
    assert "c.agent" not in sql and len(args) == 4
    fake.calls.clear()
    assert await pg_memory.heads_at_values(NUL, "n", [(mid, "h")]) == []
    assert await pg_memory.heads_at_values("o", "n", [(mid, "h")], key=("a", NUL, "s", "k")) == []
    assert await pg_memory.heads_at_values("o", "n", []) == []
    assert fake.calls == []


async def test_held_revisions_names_the_versions_the_journal_holds_under_the_key(fake: _PG) -> None:
    """A history page's versions in one statement, each matched by the namespace it is
    stored in, id, version and the key's whole identity: a version ClickHouse alone holds
    comes back in no row, and a labelled version is held under its target's derived
    shadow, where its commit wrote it."""
    held, lost, shadowed = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    fake.rows = [{"memory_id": held, "version": 7}]
    found = await pg_memory.held_revisions(
        "o",
        "k",
        [
            ("n", held, "a", "u", "s", 7),
            ("n", lost, "a", "u", "s", 9),
            ("n~derived", shadowed, "a", "u", "s", 8),
            ("n", "no-uuid", "a", "u", "s", 3),
        ],
    )
    assert found == {(held, 7)}
    sql, args = fake.only()
    assert args == (
        "o",
        "k",
        ["n", "n", "n~derived"],
        [uuid.UUID(held), uuid.UUID(lost), uuid.UUID(shadowed)],
        ["a", "a", "a"],
        ["u", "u", "u"],
        ["s", "s", "s"],
        [7, 9, 8],
    )
    # Held when the journal holds it under the namespace it is stored in and the key's
    # whole identity: the id may sit under another key, so the key, its agent and its
    # session are tested. The memory's journal rows are read once for the page, not once
    # for each version.
    assert (
        "held AS MATERIALIZED (SELECT j.namespace, j.memory_id, j.version, j.agent, "
        "j.user_id, j.session_id FROM loom.memory_journal j WHERE j.org = $1 "
        "AND j.memory_id = ANY($4::uuid[]) AND j.namespace = ANY($3::text[]) "
        "AND j.memory_key = $2)"
    ) in sql
    assert (
        "OR (w.namespace, w.memory_id, w.version, w.agent, w.user_id, w.session_id) "
        "IN (SELECT * FROM held)"
    ) in sql
    # Lost only when newer than the key's head or than a revision above the journal's
    # floor of the namespace it is stored in: an older one may be a version the journal
    # dropped past its horizon. Read once for each identity of the page in each name, over
    # every memory it lists.
    assert "FROM (SELECT DISTINCT namespace, agent, user_id, session_id FROM w) k)" in sql
    assert pg_memory._dropped_through("k", "$2", "$4::uuid[]", namespace="k.namespace") in sql
    assert (
        "JOIN keys USING (namespace, agent, user_id, session_id) WHERE w.version <= keys.dropped"
    ) in sql


def test_a_version_is_dropped_through_the_head_and_the_lowest_revision_above_the_floor() -> None:
    """The newest version a drop can have taken: at or below the key's head and below the
    lowest revision of the key above the namespace's floor among the memories given, read
    by their ids, either one alone when the other is missing (`least` passes over a
    NULL)."""
    sql = pg_memory._dropped_through("w", "$3", "$4::uuid[]")
    assert sql.startswith(
        "least(coalesce((SELECT c.version FROM loom.memory_current c "
        "WHERE c.org = $1 AND c.namespace = $2 "
        "AND (c.agent, c.user_id, c.session_id, c.memory_key) = "
        "(w.agent, w.user_id, w.session_id, $3)), 0), "
        "(SELECT min(j.version) FROM loom.memory_journal j WHERE j.org = $1 "
        "AND j.memory_id = ANY($4::uuid[]) AND j.namespace = $2 "
        "AND (j.agent, j.user_id, j.session_id, j.memory_key) = "
        "(w.agent, w.user_id, w.session_id, $3) "
        "AND j.seq > coalesce((SELECT f.through_seq FROM loom.memory_journal_floor f "
    )


async def test_held_revisions_sends_nothing_it_cannot_store(fake: _PG) -> None:
    mid = str(uuid.uuid4())
    assert await pg_memory.held_revisions("o", "k", []) == set()
    assert await pg_memory.held_revisions(NUL, "k", [("n", mid, "a", "u", "s", 1)]) == set()
    assert await pg_memory.held_revisions("o", NUL, [("n", mid, "a", "u", "s", 1)]) == set()
    assert await pg_memory.held_revisions("o", "k", [(NUL, mid, "a", "u", "s", 1)]) == set()
    assert await pg_memory.held_revisions("o", "k", [("n", mid, NUL, "u", "s", 1)]) == set()
    assert await pg_memory.held_revisions("o", "k", [("n", "no-uuid", "a", "u", "s", 1)]) == set()
    assert fake.calls == []


async def test_live_versions_judge_a_document_by_the_content_hash_it_carries(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search document that carries its row's content hash is live only while the head
    holds that content: the document of a commit a failover lost carries another hash
    than the head the authority kept. A document at or above its head is live; one below
    it with no hash is judged by the journal's newest revision at or below its version,
    read in a second statement for those alone."""
    sha, head_sha = "ab" * 32, "cd" * 32
    hashed = ("n", "a", "u", "s", "k", "semantic", 7, sha)
    above = ("n", "a", "u", "s", "k1", "", 9, "")
    bare = ("n", "a", "u", "s", "k2", "", 3, "")
    names = "namespace agent user_id session_id memory_key memory_type version content_sha256"
    mid = uuid.uuid4()

    def found(
        doc: tuple[Any, ...], head_version: int, admitted: bool = True, moved: bool = False
    ) -> dict[str, Any]:
        heads = {"memory_id": mid, "head_version": head_version, "head_sha": head_sha}
        judged = {"admitted": admitted, "moved": moved}
        return {**dict(zip(names.split(), doc, strict=True)), **heads, **judged}

    hidden = ("n", "a", "u", "s", "k3", "", 2, "")
    # A head a move deleted under "n" while the key's head under "n~derived" is one left
    # out.
    moved = ("n", "a", "u", "s", "k4", "", 1, "")
    answers = [
        [
            found(hashed, 8),
            found(above, 9),
            found(bare, 5),
            found(hidden, 4, admitted=False),
            found(moved, 3, moved=True),
        ],
        [{"i": 1}],
    ]

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        fake.calls.append((sql, args))
        # Only the columns the statement selects, as asyncpg returns them.
        return selected(sql, answers.pop(0))

    monkeypatch.setattr(pg, "fetch", fetch)
    docs = [hashed, above, bare, hidden, moved]
    # A head the label scope leaves out is reported apart, and reads no journal; so is a
    # deleted head where the key's head under its other name is left out.
    assert await pg_memory.live_versions("o", docs) == ({hashed, above, bare}, {hidden, moved})
    (heads, heads_args), (journal, journal_args) = fake.calls
    assert heads_args == (
        "o",
        ["n"] * 5,
        ["a"] * 5,
        ["u"] * 5,
        ["s"] * 5,
        ["k", "k1", "k2", "k3", "k4"],
        ["semantic", "", "", "", ""],
        [7, 9, 3, 2, 1],
        [sha, "", "", "", ""],
        ["n~derived"] * 5,
        "superseded:label",
        ["n"],
    )
    # Whether the request's label scope admits the head is read whatever the head holds.
    admitted = "coalesce((c.namespace = ANY($12::text[])), false)"
    assert f"{admitted} AS admitted" in heads
    assert "AND (h.content_sha256 = '' OR c.content_sha256 = h.content_sha256), false)" in heads
    assert "memory_journal" not in heads
    # One head a document, by index, in a probe the planner cannot flatten into a join.
    assert "CROSS JOIN LATERAL (SELECT c.memory_id, c.version, c.content_sha256" in heads
    # Under an admitted head a move deleted, and no other deletion, one probe of the key's
    # head under its other name, for a live one the scope leaves out or a newer one,
    # whatever it holds.
    by_a_move = (
        "coalesce(c.row->>'tombstoned_at' IS NOT NULL AND c.row->>'source_trace' = $11, "
        "false) AS by_a_move"
    )
    assert by_a_move in heads
    assert (
        "LIMIT 1) head LEFT JOIN LATERAL (SELECT true AS hidden FROM loom.memory_current c "
        "WHERE head.admitted AND head.by_a_move AND c.org = $1 AND c.namespace = h.other "
        "AND c.agent = h.agent AND c.user_id = h.user_id AND c.session_id = h.session_id "
        "AND c.memory_key = h.memory_key "
        "AND (c.row->>'tombstoned_at' IS NULL OR c.version > head.version) "
        f"AND NOT {admitted} LIMIT 1) other ON true "
    ) in heads
    assert heads.endswith(
        " WHERE h.version > 0 AND (head.shows OR NOT head.admitted OR other.hidden IS NOT NULL)"
    )
    # Only the document below its head reads the journal, above its namespace's floor.
    assert journal_args == ("o", ["n"], ["a"], ["u"], ["s"], ["k2"], [mid], [3], [head_sha])
    assert "AND j.version <= w.version" in journal and "memory_journal_floor" in journal
    fake.calls.clear()
    answers[:] = [[found(bare, 5)], []]
    assert await pg_memory.live_versions("o", [bare]) == (set(), set())
    # A document of a shadow asks its target for the key's other head.
    fake.calls.clear()
    answers[:] = [[]]
    await pg_memory.live_versions("o", [("n~derived", *bare[1:])])
    ((_, shadow_args),) = fake.calls
    assert shadow_args[9] == ["n"]
    fake.calls.clear()
    assert await pg_memory.live_versions("o", []) == (set(), set())
    assert fake.calls == []


@pytest.mark.parametrize(
    ("deleted", "test"),
    [(False, " AND c.row->>'tombstoned_at' IS NULL"), (True, "")],
)
async def test_live_keys_stop_at_the_first_head_of_each_key(
    fake: _PG, deleted: bool, test: str
) -> None:
    """One probe per key that ends at its first head, live by default and of any kind
    when a deleted head counts: a key every identity of the namespace holds costs one
    index entry, not one head per identity."""
    fake.rows = [{"memory_key": "a"}]
    assert await pg_memory.live_keys("o", ["n"], ["a", "b", NUL], deleted=deleted) == {"a"}
    sql, args = fake.only()
    assert args == ("o", ["n"], ["a", "b"])
    assert sql == (
        "SELECT w.memory_key FROM unnest($3::text[]) AS w(memory_key) WHERE EXISTS ("
        "SELECT 1 FROM loom.memory_current c WHERE c.org = $1 "
        "AND c.namespace = ANY($2::text[]) "
        f"AND c.memory_key = w.memory_key{test})"
    )
    fake.calls.clear()
    assert await pg_memory.live_keys("o", ["n"], [NUL], deleted=deleted) == set()
    assert await pg_memory.live_keys(NUL, ["n"], ["a"], deleted=deleted) == set()
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_cited_keys_label_columns_are_read_from_the_authoritys_live_heads(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the key, version and label columns a write's cited keys carry in a
    shadow are read from ClickHouse under the Postgres authority, where the newest heads
    live, include a deleted head's, or lose the removals that decide whether the write
    reads a head or the key and version that tell a head stored since."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    fake.rows = [
        {
            "namespace": "n~derived",
            "memory_key": "k",
            "version": 3,
            "label_set_id": Decimal(2**64 - 1),
            "input_namespaces": ["hr#0"],
            "reach_removed": ["x#0"],
        }
    ]
    got = await reads.label_rows_by_keys("o", "n~derived", ["k"], scope=WHOLE_NAMESPACE)
    assert got == [
        {
            "namespace": "n~derived",
            "memory_key": "k",
            "version": 3,
            "label_set_id": 2**64 - 1,
            "input_namespaces": ["hr#0"],
            "reach_removed": ["x#0"],
        }
    ]
    sql, args = fake.only()
    assert args == ("o", "n~derived", ["k"], 20_001) and "FROM loom.memory_current" in sql
    assert sql.startswith("SELECT DISTINCT namespace, memory_key, version, ")
    assert sql.endswith(" LIMIT $4")
    assert "tombstoned_at' IS NULL" in sql and "<> 0" in sql


@pytest.mark.asyncio
async def test_a_cited_keys_heads_past_the_bound_raise_from_the_authority(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the authority's read of the cited keys' heads answers its first rows as
    all of them: it reads one row past its bound and raises."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(reads, "_CITED_ROWS_MAX", 1)
    row = {"namespace": "n~derived", "memory_key": "k", "label_set_id": Decimal(7)}
    fake.rows = [{**row, "version": v, "input_namespaces": [], "reach_removed": []} for v in (2, 3)]
    with pytest.raises(RuntimeError, match="more than 1 heads"):
        await reads.label_rows_by_keys("o", "n~derived", ["k"], scope=WHOLE_NAMESPACE)
    assert fake.only()[1][-1] == 2


@pytest.mark.asyncio
async def test_a_writes_label_reads_a_cited_heads_label_columns_from_the_authority(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the authority's head loses a label column on its way to the label: a
    cited memory's namespaces would then leave the write's label, which reads too open."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    head = projection_row(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        session_id="s",
        memory_key="k",
        input_namespaces=["finance"],
        reach_removed=["legal#2:public"],
    )
    fake.rows = [_record(head)]
    identity = Identity(org="o", namespace="n", agent="a", user_id="u", session_id="s")
    rows = await reads.label_heads_by_keys(identity, ["k"], scope=WHOLE_NAMESPACE)
    assert rows == [
        {
            "memory_key": "k",
            "namespace": "n",
            "label_set_id": 0,
            "input_namespaces": ["finance"],
            "reach_removed": ["legal#2:public"],
        }
    ]
    sql, args = fake.only()
    assert args[1] == ["k"] and "tombstoned_at' IS NULL" in sql


async def test_label_heads_with_deleted_ones_carry_their_source_trace(fake: _PG) -> None:
    """With deleted heads the authority's label heads carry `source_trace`, which tells the
    version a move left (`labels.left_by_a_move`), as the ClickHouse read does; a read of
    live heads alone selects neither. Fails when the Postgres read drops the column, which
    judges a ref under the name a move left by that version."""
    key = ("o", "n", "a", "u", "-", "k")
    await pg_memory.label_heads_by_identity_keys([key], include_tombstoned=True)
    sql, args = fake.only()
    assert "coalesce(row->>'source_trace', '') AS source_trace" in sql
    assert "row->>'tombstoned_at' AS tombstoned_at" in sql
    assert "tombstoned_at' IS NULL" not in sql and args[5] == ["k"]
    fake.calls.clear()
    await pg_memory.label_heads_by_identity_keys([key])
    sql, _ = fake.only()
    assert "source_trace" not in sql and "tombstoned_at' IS NULL" in sql


async def test_a_postgres_head_a_move_left_judges_a_ref_by_the_other_name(
    fake: _PG, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the sync judges a stored ref by the authority's heads
    (`instructions.unserved_refs`). A ref under `n`, whose key a labelled write moved into
    `n~derived` under set 22: the head under `n` is deleted with the move's trace, so the
    ref is judged by the shadow's head, hidden from a caller who reads set 21 and served
    to one who reads set 22. Fails when the authority's head carries no `source_trace`,
    which judges the ref by the version the move left, served to every reader of `n`."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    fake.projects = True
    identity = {"org": "o", "agent": "a", "user_id": "u", "session_id": "-", "memory_key": "k"}
    labels = {"input_namespaces": [], "reach_removed": [], "actor": "", "expired": False}
    fake.rows = [
        identity
        | labels
        | {
            "namespace": "n",
            "version": 2,
            "label_set_id": 0,
            "tombstoned_at": "2026-12-01T00:00:00",
            "source_trace": SUPERSEDED_TRACE,
        },
        identity
        | labels
        | {
            "namespace": "n~derived",
            "version": 3,
            "label_set_id": 22,
            "tombstoned_at": None,
            "source_trace": "",
        },
    ]
    ref = RefRow(
        namespace="n",
        memory_id=str(uuid.uuid4()),
        agent="a",
        user_id="u",
        session_id="-",
        memory_key="k",
    )
    for read, hidden in ((21, {("o", "n", "a", "u", "-", "k")}), (22, set())):
        label = LabelScope(targets=("n",), shadows={"n~derived": (read,)})
        assert await instructions.unserved_refs("o", [ref], label) == hidden
    sql, args = fake.calls[0]
    assert "AS source_trace" in sql and args[1] == ["n", "n~derived"]
    # The same head deleted as itself, beside a person's kept version, judges the ref.
    fake.rows[0]["source_trace"] = ""
    label = LabelScope(targets=("n",), shadows={"n~derived": (21,)})
    assert await instructions.unserved_refs("o", [ref], label) == set()
