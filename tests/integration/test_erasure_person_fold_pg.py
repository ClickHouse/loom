"""Under the Postgres authority a user erasure matches a person in a writer or person column
as ClickHouse-only's lowerUTF8 does, in a database of the C locale and of another, on a
real Postgres (LOOM_PG_DSN), each test in a database of its own: the count of the memories
the person wrote under their own account (`writes_left.memories_written_left`), the
rewrite of their name on other writers' document heads
(`steps_pg.scrub_pg_document_people`) and the held heads a delivery still owes
(`steps_pg.held_unpublished_heads`) find `JOSÉ@x.io` for the spelling `josé@x.io`, as
`predicates.names_user` does (`tests/unit/test_erasure_pg_person_fold.py`), and leave
another person's `JOSÈ@x.io` (`server/erasure/store/pg_spellings.py`)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import mode_steps, pg
from server.erasure.domain.scopes import ERASED
from server.erasure.store import mutations, steps_pg, writes_left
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


async def _memory(org: str, key: str, actor: str) -> None:
    await pg.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, 'a', '-', '-', $3, $4, 1, 1, '', $5)",
        org,
        NS,
        key,
        uuid.uuid4(),
        {"actor": actor},
    )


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
