"""The store's delegation rows: a member's grant and verifier, the once-per-interval
claim of a private line, and how forget, the sweep and the migration treat them."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import loom
import pytest
from conftest import RETURN_URL, Backend
from fake_loom import FakeLoom
from loom.errors import DelegationRequired
from loom_chat_app.delegation import (
    StoreGrants,
    open_state,
    person_grants,
    sign_state,
    state_key,
)
from loom_chat_app.store.base import Store
from loom_chat_app.store.embedded import EmbeddedStore
from loom_chat_app.store.postgres import PostgresStore

PLATFORM, WORKSPACE = "testing", "workspace-1"
ALICE, BOB = "alice@example.com", "bob@example.com"
DAY = timedelta(days=1)
WEEK = timedelta(days=7)
KEY = b"k" * 32


def now() -> datetime:
    return datetime.now(UTC)


async def claim(store: Store, requester: str, at: datetime, target: str = "consent") -> bool:
    return await store.claim_prompt(PLATFORM, WORKSPACE, requester, "consent", target, WEEK, at)


async def live(store: Store, requester: str, at: datetime) -> bool:
    return await store.prompt_live(PLATFORM, WORKSPACE, requester, "consent", "consent", WEEK, at)


async def keys(store: Store, requester: str, person: str) -> dict[str, str]:
    asked = (f"grant:{person}", f"verifier:{person}")
    return await store.grant_get(PLATFORM, WORKSPACE, requester, asked)


async def test_grants_round_trip_per_member(store: Store) -> None:
    put = {f"grant:{ALICE}": "grant-1", f"verifier:{ALICE}": "verifier-1"}
    await store.grant_put(PLATFORM, WORKSPACE, "U1", put, (), now())
    assert await keys(store, "U1", ALICE) == put
    # The same person asked through another member, or another workspace, has no rows.
    assert await keys(store, "U2", ALICE) == {}
    assert await store.grant_get(PLATFORM, "workspace-2", "U1", list(put)) == {}
    await store.grant_put(
        PLATFORM, WORKSPACE, "U1", {f"grant:{ALICE}": "grant-2"}, {f"verifier:{ALICE}"}, now()
    )
    assert await keys(store, "U1", ALICE) == {f"grant:{ALICE}": "grant-2"}


async def test_a_prompt_is_claimed_once_per_interval(store: Store) -> None:
    t0 = now()
    assert not await live(store, "U1", t0)
    assert await claim(store, "U1", t0)
    assert not await claim(store, "U1", t0 + WEEK - timedelta(seconds=1))
    assert await live(store, "U1", t0 + WEEK - timedelta(seconds=1))
    assert not await live(store, "U1", t0 + WEEK)
    # Another line, or the same line to another member, is claimed on its own.
    assert await claim(store, "U1", t0, target="source-1")
    assert await claim(store, "U2", t0)
    assert await claim(store, "U1", t0 + WEEK)
    assert await live(store, "U1", t0 + WEEK)


async def test_a_claim_given_back_lets_the_line_go_again(store: Store) -> None:
    t0 = now()
    assert await claim(store, "U1", t0)
    # Only the claim made at that time goes: another time's stands.
    later = t0 + timedelta(seconds=1)
    await store.release_prompt(PLATFORM, WORKSPACE, "U1", "consent", "consent", later)
    assert not await claim(store, "U1", later)
    await store.release_prompt(PLATFORM, WORKSPACE, "U1", "consent", "consent", t0)
    assert not await live(store, "U1", later)
    assert await claim(store, "U1", later)


async def test_of_claims_made_at_once_exactly_one_wins(store: Store) -> None:
    t0 = now()
    won = await asyncio.gather(*(claim(store, "U1", t0) for _ in range(8)))
    assert sorted(won) == [False] * 7 + [True]
    later = t0 + WEEK
    won = await asyncio.gather(*(claim(store, "U1", later) for _ in range(8)))
    assert sorted(won) == [False] * 7 + [True]


async def test_forget_deletes_a_members_grants_and_prompts(
    store: Store, bot: loom.Agent, fake_loom: FakeLoom
) -> None:
    await store.grant_put(PLATFORM, WORKSPACE, "U1", {f"verifier:{ALICE}": "verifier-1"}, (), now())
    async with person_grants(
        store,
        bot,
        ALICE,
        return_url=RETURN_URL,
        platform=PLATFORM,
        workspace=WORKSPACE,
        requester="U1",
    ) as client:
        await client.redeem("code-1", person=ALICE)
    assert await keys(store, "U1", ALICE) == {f"grant:{ALICE}": "grant-1"}
    assert await claim(store, "U1", now())
    await store.grant_put(PLATFORM, WORKSPACE, "U2", {f"grant:{BOB}": "grant-9"}, (), now())
    assert await claim(store, "U2", now())

    assert await store.forget(PLATFORM, "U1", None) == (0, 0, 1, 1)
    assert await keys(store, "U1", ALICE) == {}
    assert not await live(store, "U1", now())
    assert await keys(store, "U2", BOB) == {f"grant:{BOB}": "grant-9"}
    assert await live(store, "U2", now())
    assert await store.forget(PLATFORM, "U2", "workspace-2") == (0, 0, 0, 0)


async def test_the_sweep_deletes_old_prompts_and_unused_verifiers_only(
    store: Store, bot: loom.Agent
) -> None:
    two_days_ago = now() - 2 * DAY
    old = {f"grant:{ALICE}": "grant-1", f"verifier:{ALICE}": "verifier-1"}
    await store.grant_put(PLATFORM, WORKSPACE, "U1", old, (), two_days_ago)
    await store.grant_put(PLATFORM, WORKSPACE, "U2", {f"verifier:{BOB}": "v-2"}, (), two_days_ago)
    # The SDK reuses a stored verifier without writing it: a call that asks for consent
    # writes it back, so the verifier of a link sent now outlives the sweep.
    with pytest.raises(DelegationRequired):
        async with person_grants(
            store,
            bot,
            BOB,
            return_url=RETURN_URL,
            platform=PLATFORM,
            workspace=WORKSPACE,
            requester="U2",
        ):
            raise DelegationRequired("ask for consent", consent_link="")
    assert await claim(store, "U1", now() - timedelta(days=91))
    assert await claim(store, "U2", now() - timedelta(days=89))

    assert await store.sweep(retention_days=7, batch=1) == (0, 0, 1, 1)
    assert await keys(store, "U1", ALICE) == {f"grant:{ALICE}": "grant-1"}
    assert await keys(store, "U2", BOB) == {f"verifier:{BOB}": "v-2"}
    assert not await live(store, "U1", now())
    assert await store.prompt_live(PLATFORM, WORKSPACE, "U2", "consent", "consent", 90 * DAY, now())


async def test_store_grants_records_what_to_write_back() -> None:
    grants = StoreGrants({"grant:a": "g", "verifier:a": "v"})
    grants.put("grant:a", "g2")
    grants.drop("verifier:a")
    grants.rewrite("verifier:a")  # dropped: nothing to write back
    assert grants.changes() == ({"grant:a": "g2"}, {"verifier:a"})
    grants.put("verifier:a", "v2")
    assert grants.changes() == ({"grant:a": "g2", "verifier:a": "v2"}, set())
    assert grants.get("verifier:a") == "v2"


def test_a_state_opens_only_with_its_key_and_before_its_end() -> None:
    t0 = now()
    state = sign_state(KEY, ALICE, PLATFORM, WORKSPACE, "U1", t0)
    claims = open_state(KEY, state, t0 + timedelta(minutes=59))
    assert claims is not None
    assert (claims.person, claims.platform, claims.workspace, claims.requester) == (
        ALICE,
        PLATFORM,
        WORKSPACE,
        "U1",
    )
    assert open_state(KEY, state, t0 + timedelta(hours=1)) is None
    assert open_state(b"x" * 32, state, t0) is None
    payload, _, mac = state.partition(".")
    assert open_state(KEY, f"{payload}x.{mac}", t0) is None
    for value in ("", ".", "no-dot", "é.é"):
        assert open_state(KEY, value, t0) is None


def test_a_state_key_holds_32_bytes_or_more(tmp_path: Path) -> None:
    path = tmp_path / "state-key"
    path.write_text("k" * 32 + "\n")
    assert state_key(path) == b"k" * 32
    path.write_text("k" * 31)
    with pytest.raises(ValueError):
        state_key(path)


async def test_the_migration_applies_once_under_two_starts(
    backend: Backend, tmp_path: Path
) -> None:
    # A store as the previous release left it, before the delegation tables and every
    # migration after them.
    undo = (
        "DROP INDEX chat_turns_unsettled",
        "ALTER TABLE chat_turns DROP COLUMN stop_requested_at",
        "DROP TABLE chat_delegation",
        "DROP TABLE chat_prompts",
        "UPDATE chat_app_meta SET value = '1' WHERE key = 'schema_version'",
    )
    stores: list[Store]
    if backend.kind == "postgres":
        for sql in undo:
            await backend.pg(sql)
        dsn_file = tmp_path / "dsn-2"
        dsn_file.write_text(backend.dsn)
        stores = [PostgresStore(dsn_file, pool_size=2) for _ in range(2)]
    else:
        for sql in undo:
            backend.lite(sql)
        assert backend.path is not None
        stores = [EmbeddedStore(backend.path) for _ in range(2)]
    await asyncio.gather(*(s.open() for s in stores))
    try:
        for s in stores:
            await s.grant_put(PLATFORM, WORKSPACE, "U1", {f"grant:{ALICE}": "g"}, (), now())
            assert await keys(s, "U1", ALICE) == {f"grant:{ALICE}": "g"}
    finally:
        for s in stores:
            await s.close()
    query = "SELECT value FROM chat_app_meta WHERE key = 'schema_version'"
    rows = await backend.pg(query) if backend.kind == "postgres" else backend.lite(query)
    assert [row[0] for row in rows] == ["3"]
