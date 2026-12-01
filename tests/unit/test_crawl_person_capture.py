"""Cleanup captures real verified canonical identities before their ties disappear."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth import person_erasure as erasure
from server.core.errors import BackendUnavailableError
from server.core.secrets_at_rest import seal
from tests.unit.test_connected_source_authority import world as world

pytestmark = pytest.mark.asyncio


async def test_capture_retains_verified_canonical_subject_not_email_or_memory_user_id(
    world,
) -> None:
    world, _http = world
    encoded = await erasure.capture("scim-person-id", "person@example.com", {"person": {"team"}})
    captured = erasure.load("scim-person-id", encoded)
    assert captured.id == "scim-person-id"
    assert captured.people == (
        erasure.Person("team", "person", ("person@example.com",), ("person", "person@example.com")),
    )
    assert "person@example.com" not in encoded and "person@example.com" not in repr(captured)
    assert world.directory_reads > 0 and not world.native_requests and not world.writes


async def test_contact_spelling_without_actual_verified_tie_cannot_capture_another_person(
    world,
) -> None:
    world, _http = world
    with pytest.raises(BackendUnavailableError):
        await erasure.capture("scim-person-id", "unverified@example.com", {"person": {"team"}})
    assert not world.native_requests and not world.writes


async def test_capture_cannot_be_replayed_for_a_different_deleted_identity(world) -> None:
    encoded = await erasure.capture("scim-person-id", "person@example.com", {"person": {"team"}})
    with pytest.raises(BackendUnavailableError):
        erasure.load("another-scim-id", encoded)


@pytest.mark.parametrize(
    "change",
    [
        {"format": True},
        {"id": "another"},
        {
            "people": [
                {
                    "org": "team",
                    "subject": "person",
                    "emails": ["Unverified@example.com"],
                    "spellings": ["person"],
                }
            ]
        },
        {
            "people": [
                {
                    "org": "team",
                    "subject": "person",
                    "emails": [],
                    "spellings": ["person"],
                    "user_id": "person",
                }
            ]
        },
    ],
)
async def test_malformed_sealed_metadata_never_turns_into_cleanup_authority(
    world, change: Any
) -> None:
    value = {
        "format": 2,
        "id": "scim-person-id",
        "people": [
            {
                "org": "team",
                "subject": "person",
                "emails": ["person@example.com"],
                "spellings": ["person", "person@example.com"],
            },
        ],
        "workspaces": [],
        "prepared": False,
    } | change
    encoded = seal(erasure.PURPOSE, json.dumps(value))
    with pytest.raises(BackendUnavailableError):
        erasure.load("scim-person-id", encoded)


class _Fence:
    def __init__(self, *, crawled: bool, pending: bool) -> None:
        self.crawled, self.pending = crawled, pending
        self.reads: list[dict[str, Any]] = []
        self.mutations: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        if "FROM loom.knowledge_sources" in sql:
            assert "credential_mode = 'crawl'" in sql and "FINAL" not in sql
            return {"n": int(self.crawled)}
        assert sql.startswith("SELECT 1 AS pending FROM loom.scim_users FINAL")
        assert (
            "has(crawl_erasure_orgs, '*')" in sql and "has(crawl_erasure_orgs, {org:String})" in sql
        )
        self.reads.append(params or {})
        return {"pending": 1} if self.pending else None

    async def execute(self, sql: str, **kwargs: Any) -> None:
        self.mutations.append(sql)


@pytest.mark.parametrize(("crawled", "pending"), [(False, True), (True, False), (True, True)])
async def test_a_pending_scim_erasure_fences_the_orgs_crawls_once_crawls_exist(
    crawled: bool, pending: bool
) -> None:
    rows = _Fence(crawled=crawled, pending=pending)
    if crawled and pending:
        with pytest.raises(BackendUnavailableError):
            await erasure.require_settled("team", ch=rows)
    else:
        await erasure.require_settled("team", ch=rows)
    assert rows.reads == ([{"org": "team"}] if crawled else [])


@pytest.mark.parametrize("crawled", [False, True])
async def test_only_the_first_crawl_source_settles_earlier_deletions(crawled: bool) -> None:
    rows = _Fence(crawled=crawled, pending=True)
    await erasure.settle_before_first_crawl(ch=rows)
    if crawled:
        assert rows.mutations == []
    else:
        (sql,) = rows.mutations
        assert "crawl_erasure_done = true, crawl_erasure_enc = ''" in sql


async def test_a_capsule_records_the_orgs_its_fence_holds(world) -> None:
    from server.auth import scim

    world, _http = world
    encoded = await erasure.capture("scim-person-id", "person@example.com", {"person": {"team"}})
    assert scim._capsule_orgs({"id": "scim-person-id", "crawl_erasure_enc": encoded}) == ["team"]
    # Without a capsule the row keeps what it recorded: `*` until the orgs are known.
    assert scim._capsule_orgs(
        {"id": "x", "crawl_erasure_enc": "", "crawl_erasure_orgs": ["*"]}
    ) == ["*"]
