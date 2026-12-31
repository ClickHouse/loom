"""The audit key under the Postgres authority on a real Postgres (LOOM_PG_DSN), each test in
a database of its own, and ClickHouse (LOOM_CH_HOST): the upgrade's copy of a key made under
ClickHouse-only, signing and verifying after it, a reseal under a new sealing root, a
rotation whose retired key is blanked past its grace, and two rotations at once."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.cli import secrets as secrets_cli
from server.core import audit_keys, mode_steps, pg, secrets_at_rest
from server.core.ch import query_tag
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

BODY = "acme audit checkpoint 1\n"


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    """A ClickHouse that holds no audit key: the copy reads every ClickHouse row and deletes
    what it copied, so a key a server signs with there would be lost. The rows a test wrote
    and the copy did not delete go at the end."""
    from server.core.ch import get_client

    client = get_client()
    await client.connect()
    held = await client.query_one("SELECT count() AS n FROM loom.audit_keys FINAL")
    if held and held["n"]:
        await client.disconnect()
        pytest.skip("this ClickHouse holds an audit key a server signs with; the copy deletes it")
    made: list[str] = []
    try:
        yield client, made
    finally:
        if made:
            await client.execute(
                "DELETE FROM loom.audit_keys WHERE kid IN {kids:Array(String)}", {"kids": made}
            )
        await client.disconnect()


@pytest.fixture
async def admin(monkeypatch: pytest.MonkeyPatch, ch: Any) -> AsyncIterator[Any]:
    """The server's pool on a migrated database of the test's own, a connection to it, and
    an audit key view this process has not read."""
    import asyncpg

    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        monkeypatch.setattr(mode_steps, "_passed", set())  # another database's steps
        audit_keys._reset_for_tests()
        secrets_at_rest._reset_for_tests()
        conn = await asyncpg.connect(dsn)
        try:
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()
            audit_keys._reset_for_tests()
            secrets_at_rest._reset_for_tests()


async def _copied(ch: Any) -> str:
    """A key made in ClickHouse as a ClickHouse-only deployment's upkeep makes it, then the
    upgrade's boot copy: the kid."""
    from server import boot
    from server.erasure.domain.scopes import Unfinished

    client, made = ch
    now = datetime.now(UTC).replace(tzinfo=None)
    row = audit_keys._new_row(now, now)
    await client.insert(audit_keys.TABLE, [row], settings={"async_insert": 0})
    made.append(str(row["kid"]))
    with pytest.raises(mode_steps.StepOpen):
        await mode_steps.ready(audit_keys.STEP)
    assert not await audit_keys.ready()
    with query_tag(f"boot.{audit_keys.STEP}"):
        copied = await mode_steps.run_once(
            audit_keys.STEP, boot.MODE_STEPS[audit_keys.STEP](client, Unfinished())
        )
    assert copied == 1
    audit_keys._reset_for_tests()
    return str(row["kid"])


async def _private(admin: Any) -> dict[str, str]:
    rows = await admin.fetch("SELECT kid, sealed_private FROM loom.audit_keys")
    return {r["kid"]: r["sealed_private"] for r in rows}


async def test_a_copied_key_signs_and_clickhouse_keeps_none(admin: Any, ch: Any) -> None:
    client, _ = ch
    kid = await _copied(ch)
    assert set(await _private(admin)) == {kid}
    left = await client.query_all(
        "SELECT kid FROM loom.audit_keys FINAL WHERE kid = {kid:String}", params={"kid": kid}
    )
    assert left == []
    assert await audit_keys.ready()
    assert (await audit_keys.active()).kid == kid
    note = await audit_keys.sign_note(BODY)
    vkeys = [vkey for _, vkey in await audit_keys.public_keys()]
    assert audit_keys.verify_note(note, vkeys)
    assert not audit_keys.verify_note(note.replace("checkpoint 1", "checkpoint 2"), vkeys)


async def test_a_reseal_moves_the_key_to_the_new_sealing_root_and_it_still_signs(
    admin: Any, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = ch
    kid = await _copied(ch)
    old_note = await audit_keys.sign_note(BODY)
    monkeypatch.setattr(settings, "sealing_secret_previous", settings.sealing_secret)
    monkeypatch.setattr(settings, "sealing_secret", secrets.token_hex(32))
    counts, lost = await secrets_cli.reseal_postgres(dry_run=False)
    assert counts["loom.audit_keys.sealed_private"] == 1
    assert "loom.audit_keys.sealed_private" not in lost
    sealed = (await _private(admin))[kid]
    assert secrets_at_rest.sealed_root("audit_key", sealed) == "sealing"
    # The previous root dropped and the signing root replaced: the key opens under the
    # sealing root alone.
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    monkeypatch.setattr(settings, "jwt_secret", secrets.token_urlsafe(48))
    audit_keys._reset_for_tests()
    vkeys = [vkey for _, vkey in await audit_keys.public_keys()]
    assert audit_keys.verify_note(old_note, vkeys)
    assert audit_keys.verify_note(await audit_keys.sign_note(BODY), vkeys)
    assert (await secrets_cli.reseal_postgres(dry_run=True))[0][
        "loom.audit_keys.sealed_private"
    ] == 0
    assert not await client.query_all(
        "SELECT kid FROM loom.audit_keys FINAL WHERE kid = {kid:String}", params={"kid": kid}
    )


async def test_rotate_then_upkeep_past_the_grace_blanks_the_retired_key(
    admin: Any, ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await _copied(ch)
    note = await audit_keys.sign_note(BODY)
    new = await audit_keys.rotate()
    assert new != old
    both = await audit_keys.sign_note(BODY, kids=[old, new])
    vkeys = [vkey for _, vkey in await audit_keys.public_keys()]
    assert audit_keys.verify_note(both, vkeys)
    assert audit_keys.verify_note(note, vkeys)
    # Past the grace: the retired key's time plus a day lies behind the clock.
    monkeypatch.setattr(audit_keys, "_RETIRED_SIGN_GRACE_S", -(10**6))
    assert await audit_keys.ensure(keep=()) is None
    private = await _private(admin)
    assert private[old] == "" and private[new]
    with pytest.raises(audit_keys.AuditKeyGone):
        await audit_keys.sign_note(BODY, kids=[old])
    # Its public half stays: an earlier note still verifies.
    vkeys = [vkey for _, vkey in await audit_keys.public_keys()]
    assert audit_keys.verify_note(note, vkeys)


async def test_two_rotations_at_once_leave_one_key_unretired(admin: Any, ch: Any) -> None:
    old = await _copied(ch)
    made = await asyncio.gather(audit_keys.rotate(), audit_keys.rotate())
    unretired = await admin.fetch("SELECT kid FROM loom.audit_keys WHERE retired_at IS NULL")
    assert len(unretired) == 1 and unretired[0]["kid"] in made, (made, unretired)
    assert set(await _private(admin)) == {old, *made}
