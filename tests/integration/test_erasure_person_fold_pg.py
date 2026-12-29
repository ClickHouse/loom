"""Under the Postgres authority a user erasure matches a person in a writer or person column
as ClickHouse-only's lowerUTF8 does, in a database of the C locale and of another, on a
real Postgres (LOOM_PG_DSN), each test in a database of its own: the count of the memories
the person wrote under their own account (`writes_left.memories_written_left`), the
rewrite of their name on other writers' document heads
(`steps_pg.scrub_pg_document_people`), the held heads a delivery still owes
(`steps_pg.held_unpublished_heads`), the memories that are the person's own
(`memory_names.named_memories`), and the count and the rewrite of their name as the
principal of an act on another writer's memory (`steps_pg.pg_residue`,
`steps_pg.scrub_pg_principals`) find `JOSÉ@x.io` for the spelling `josé@x.io`, as
`predicates.names_user` does (`tests/unit/test_erasure_pg_person_fold.py`), and leave
another person's `JOSÈ@x.io` (`server/erasure/store/pg_spellings.py`). So do the count and
the rewrite of the name in a conflict's `resolve:` marker, as ClickHouse-only's RE2 reads
`predicates.resolver_pattern`, and the count and the delete of the label sets holding a
person entry of the user (`steps_pg.delete_pg_label_sets_by_user`). Among many writers
beyond ASCII, the count of the memories the person wrote reads a bounded number of rows."""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import mode_steps, pg
from server.erasure.domain.scopes import ERASED
from server.erasure.store import memory_names, mutations, steps_pg, writes_left
from server.erasure.store.exports import Shown
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "docs"
SPELLING = "josé@x.io"
# The person under a capital beyond ASCII, under ASCII capitals, and another person.
JOSE, ASCII_CAPS, OTHER = "JOSÉ@x.io", "JOSé@X.IO", "JOSÈ@x.io"


@pytest.fixture
async def database(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """The server's pool, under the Postgres authority, on a migrated database of the
    test's own of the locale the test names (an indirect parameter)."""
    async with own_database(locale=request.param) as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        monkeypatch.setattr(mode_steps, "_passed", set())
        try:
            yield
        finally:
            await pg.close_pool()


async def _memory(org: str, key: str, actor: str, *, journal: int = 0, **acts: str) -> str:
    """The head of a memory `actor` wrote, with the principals of `acts`, and with
    `journal`, a seq, its revision in the journal too: the memory's id."""
    memory_id = uuid.uuid4()
    row = {"actor": actor, **acts}
    await pg.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, 'a', '-', '-', $3, $4, 1, 1, '', $5)",
        org,
        NS,
        key,
        memory_id,
        row,
    )
    if journal:
        await pg.execute(
            "INSERT INTO loom.memory_journal (org, namespace, seq, committed_at, user_id, "
            "agent, session_id, memory_key, memory_id, version, content_sha256, actor, "
            "source_class, payload) VALUES ($1, $2, $3, now(), '-', 'a', '-', $4, $5, 1, '', "
            "$6, 'direct', jsonb_build_object('row', $7::jsonb, 'audit', '{}'::jsonb))",
            org,
            NS,
            journal,
            key,
            memory_id,
            actor,
            row,
        )
    return str(memory_id)


async def _memories(org: str, written: list[tuple[str, str]]) -> None:
    """A head for each (namespace, writer) of `written`."""
    await pg.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "SELECT $1, ns, 'a', '-', '-', 'k' || i, gen_random_uuid(), 1, 1, '', "
        "jsonb_build_object('actor', actor) "
        "FROM unnest($2::text[], $3::text[]) WITH ORDINALITY AS w(ns, actor, i)",
        org,
        [ns for ns, _ in written],
        [actor for _, actor in written],
    )


class _NoHistory:
    """ClickHouse, holding no version of these memories."""

    async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return []


async def _head(org: str, uri: str, row: dict[str, Any], *, owed: bool = False) -> None:
    head = {"tags": [], "blob_path": "", **row}
    await pg.execute(
        "INSERT INTO loom.knowledge_heads (org, namespace, source_uri, version, revision, "
        "deleted, user_id, row) VALUES ($1, $2, $3, 1, 1, false, 'bo', $4::jsonb)",
        org,
        NS,
        uri,
        head,
    )
    if owed:
        await pg.execute(
            "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version, "
            "user_id, row, targets, lease_until, settled) "
            "VALUES ($1, $2, $3, 1, 'bo', $4::jsonb, 1, now(), false)",
            org,
            NS,
            uri,
            head,
        )


@pytest.mark.parametrize("database", ["C", "en_US.utf8"], indirect=True)
@pytest.mark.usefixtures("database")
async def test_a_capital_beyond_ascii_is_matched_as_clickhouse_only_matches_it() -> None:
    org = unique_org("pg-fold")
    for key, actor in (
        ("mine", f"human:{JOSE}"),
        ("caps", f"human:{ASCII_CAPS}"),
        ("theirs", f"human:{OTHER}"),
    ):
        await _memory(org, key, actor)
    # The memories the person wrote, whatever the case of their writer; not the other's.
    left = await writes_left.memories_written_left(org, "u", [SPELLING], shown=Shown())
    assert left == ([(NS, 2)], False)

    await _head(org, "doc://named.md", {"published_by": f"human:{JOSE}"}, owed=True)
    await _head(org, "doc://theirs.md", {"published_by": f"human:{OTHER}"}, owed=True)
    # A held head a delivery still owes is the person's when it names them.
    owed = await steps_pg.held_unpublished_heads(
        org, [NS], [], ["doc://named.md", "doc://theirs.md"], [], spellings=[SPELLING]
    )
    assert {r["source_uri"]: (r["mine"], r["users_delivery"]) for r in owed} == {
        "doc://named.md": (True, True),
        "doc://theirs.md": (False, False),
    }
    # The rewrite stands ERASED in for the person's name, on the head and the owed row,
    # and keeps the other's.
    with mutations.saga_scope(str(uuid.uuid4())), mutations.step_scope("document_people.scrub"):
        done = await steps_pg.scrub_pg_document_people(org, [SPELLING])
    assert done == (2, [(NS, "doc://named.md")])
    for table in ("loom.knowledge_heads", "loom.knowledge_deliveries"):
        rows = await pg.fetch(
            f"SELECT source_uri, row->>'published_by' AS p FROM {table} WHERE org = $1", org
        )
        assert {r["source_uri"]: r["p"] for r in rows} == {
            "doc://named.md": ERASED,
            "doc://theirs.md": f"human:{OTHER}",
        }


@pytest.mark.parametrize("database", ["C", "en_US.utf8"], indirect=True)
@pytest.mark.usefixtures("database")
async def test_a_memory_principal_beyond_ascii_is_matched_as_clickhouse_only_matches_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("pg-fold")
    monkeypatch.setattr(memory_names, "_default_client", _NoHistory)
    own = await _memory(org, "own", f"human:{JOSE}", journal=1)
    checked = {"verified_by": f"human:{JOSE}", "locked_by": f"human:{JOSE}"}
    await _memory(org, "checked", "human:ann@x.io", journal=2, **checked)
    await _memory(org, "other", "human:ann@x.io", journal=3, verified_by=f"human:{OTHER}")
    # The memory the person wrote first and last is their own, its writer kept.
    named = await memory_names.named_memories(org, [SPELLING])
    assert named == memory_names.Named(own=[(NS, own)])
    # Their check and lock of another writer's memory, on its head and its journal row,
    # counted and rewritten; the other person's check kept.
    principals = {
        f"{act}:pg:{table}"
        for act in checked
        for table in ("loom.memory_current", "loom.memory_journal")
    }
    residue = await steps_pg.pg_residue(org, "user_id", "u", spellings=[SPELLING])
    assert {k: residue[k] for k in steps_pg.PG_PRINCIPAL_CENSUS if residue[k]} == dict.fromkeys(
        principals, 1
    )
    assert await steps_pg.scrub_pg_principals(org, [SPELLING]) == 2
    heads = await pg.fetch(
        "SELECT memory_key, row->>'actor' AS a, row->>'verified_by' AS v, "
        "row->>'locked_by' AS l FROM loom.memory_current WHERE org = $1",
        org,
    )
    journal = await pg.fetch(
        "SELECT memory_key, actor AS a, payload->'row'->>'verified_by' AS v, "
        "payload->'row'->>'locked_by' AS l FROM loom.memory_journal WHERE org = $1",
        org,
    )
    erased = f"human:{ERASED}"
    for rows in (heads, journal):
        assert {r["memory_key"]: (r["a"], r["v"], r["l"]) for r in rows} == {
            "own": (f"human:{JOSE}", None, None),
            "checked": ("human:ann@x.io", erased, erased),
            "other": ("human:ann@x.io", f"human:{OTHER}", None),
        }
    residue = await steps_pg.pg_residue(org, "user_id", "u", spellings=[SPELLING])
    assert not any(residue[k] for k in steps_pg.PG_PRINCIPAL_CENSUS)


async def _label_set(org: str, set_id: int, *entries: str) -> None:
    await pg.execute(
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces) "
        "VALUES ($1, $2, $3, $4)",
        org,
        f"{NS}~derived",
        set_id,
        list(entries),
    )


@pytest.mark.parametrize("database", ["C", "en_US.utf8"], indirect=True)
@pytest.mark.usefixtures("database")
async def test_a_marker_and_a_label_set_beyond_ascii_are_erased_as_clickhouse_only_erases_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org = unique_org("pg-fold")
    monkeypatch.setattr(memory_names, "_default_client", _NoHistory)
    # The user also goes by a name with a dotless ı, whose capital is not I: RE2 leaves
    # `YILMAZ`, and so must Postgres under every locale. RE2 rewrites a marker that spells
    # the user's k and s with the Kelvin sign and the long s, and one that spells their ΐ
    # by its other code point, and so must Postgres.
    spellings = [SPELLING, "yılmaz@x.io", "kosé@x.io", "\u0390da@x.io"]
    by = {
        "m1": JOSE,
        "m2": OTHER,
        "m3": "YILMAZ@x.io",
        "m4": "\u212aO\u017fÉ@x.io",
        "m5": "\u1fd3DA@x.io",
    }
    at = "2026-01-01 00:00:00.000"
    for n, (key, name) in enumerate(by.items(), start=1):
        trace = f"resolve:keep:human:{name}"
        await _memory(org, key, "human:ann@x.io", journal=n, source_trace=trace, updated_at=at)
    await _label_set(org, 1, "docs#1", f"user:{JOSE}")
    await _label_set(org, 2, f"user:{JOSE}/bot#kept")
    await _label_set(org, 3, f"user:{OTHER}", "user:YILMAZ@x.io")
    named = await memory_names.named_memories(org, spellings)
    assert [ns for ns, _ in named.resolves] == [NS] * 3
    marked = [f"source_trace:pg:{t}" for t in ("loom.memory_current", "loom.memory_journal")]
    residue = await steps_pg.pg_residue(org, "user_id", "u", spellings=spellings)
    assert {k: residue[k] for k in (*marked, "pg:loom.label_sets")} == {
        **dict.fromkeys(marked, 3),
        "pg:loom.label_sets": 2,
    }

    # The marked memories' heads and journal rows rewritten, and the person's two label sets.
    assert await steps_pg.scrub_pg_principals(org, spellings) == 6
    assert await steps_pg.delete_pg_label_sets_by_user(org, "u", spellings) == 2
    erased = f"resolve:keep:human:{ERASED}"
    traces = {
        "m1": erased,
        "m2": f"resolve:keep:human:{OTHER}",
        "m3": "resolve:keep:human:YILMAZ@x.io",
        "m4": erased,
        "m5": erased,
    }
    heads = await pg.fetch(
        "SELECT memory_key, row->>'source_trace' AS t FROM loom.memory_current WHERE org = $1",
        org,
    )
    journal = await pg.fetch(
        "SELECT memory_key, payload->'row'->>'source_trace' AS t FROM loom.memory_journal "
        "WHERE org = $1",
        org,
    )
    for rows in (heads, journal):
        assert {r["memory_key"]: r["t"] for r in rows} == traces
    sets = await pg.fetch("SELECT label_set_id FROM loom.label_sets WHERE org = $1", org)
    assert [r["label_set_id"] for r in sets] == [3]
    residue = await steps_pg.pg_residue(org, "user_id", "u", spellings=spellings)
    assert not any(residue[k] for k in (*marked, "pg:loom.label_sets"))


@pytest.mark.parametrize("database", ["C", "en_US.utf8"], indirect=True)
@pytest.mark.usefixtures("database")
async def test_the_count_reads_a_bounded_number_of_rows_among_many_writers_beyond_ascii(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Among many writers beyond ASCII, each in every namespace, the count of the memories
    the person wrote finds them under the Kelvin sign and the dotted capital I, as
    lowerUTF8 does, and leaves another person whose name differs from theirs only there.
    It returns the writers that may be the person's, each once, then at most one namespace
    past the list's bound, however many writers a namespace holds. A spelling with no
    pattern, whose writers fold to it, reads the count alone."""
    org = unique_org("pg-fold")
    namespaces = [f"ns-{i:03d}" for i in range(writes_left.NAMESPACES_MAX + 20)]
    others = [f"human:{chr(0x4E00 + 7 * i)}{chr(0x5000 + 3 * i)}@x.io" for i in range(40)]
    others.append("human:\u212aEMAL.INCE@x.io")  # kemal.ince@x.io
    mine = [
        "human:KEMAL.\u0130NCE@x.io",
        "human:\u212aemal.i\u0307nce@x.io",
        "process:kemal.i\u0307nce@x.io",
        "human:user:KEMAL.\u0130NCE@X.IO",
    ]
    person = [(ns, mine[i % len(mine)]) for i, ns in enumerate(namespaces[:-10])]
    person += [(namespaces[0], actor) for actor in mine[1:]]
    await _memories(org, [(ns, actor) for ns in namespaces for actor in others] + person)

    returned: list[int] = []
    fetch = pg.fetch

    async def _counted(sql: str, *args: Any) -> Any:
        rows = await fetch(sql, *args)
        if "FROM loom.memory_current" in sql:
            returned.append(len(rows))
        return rows

    monkeypatch.setattr(pg, "fetch", _counted)
    # What `kemal.İnce@x.io` lowers to.
    left = await writes_left.memories_written_left(
        org, "u", ["kemal.i\u0307nce@x.io"], shown=Shown()
    )
    expected = sorted(Counter(ns for ns, _ in person).items())
    assert left == (expected[: writes_left.NAMESPACES_MAX], True)
    # The person's four writers and the other Kelvin writer, then the namespaces.
    assert returned == [len(mine) + 1, writes_left.NAMESPACES_MAX + 1]

    returned.clear()
    cjk = others[0].removeprefix("human:")
    left = await writes_left.memories_written_left(org, "u", [cjk], shown=Shown())
    assert left == ([(ns, 1) for ns in namespaces[: writes_left.NAMESPACES_MAX]], True)
    assert returned == [writes_left.NAMESPACES_MAX + 1]
