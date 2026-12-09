"""`reader_counts` and `member_count` agree on which grants make a collection read, on
clickhouse-local against the real tables: a person, a group, an agent and everyone do; a
service account, a pending request and a revoked grant do not. A user erasure's status
names a source by the first, the people list counts by the second, so a collection one
calls unread and the other calls read would be named wrongly."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.store import grants
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
# One collection per kind of grant row: (subject, status, revoked), and whether it reads.
_GRANTS: dict[str, tuple[str, str, bool, bool]] = {
    "col-person": ("user:dana", "active", False, True),
    "col-handle": ("Dana@Corp.example", "active", False, True),
    "col-group": ("group:finance", "active", False, True),
    "col-agent": ("agent:helper", "active", False, True),
    "col-everyone": ("everyone", "active", False, True),
    "col-star": ("*", "active", False, True),
    "col-service": ("sa:sync", "active", False, False),
    "col-service-cased": ("SA:Sync", "active", False, False),
    "col-pending": ("user:erin", "pending", False, False),
    "col-revoked": ("user:frank", "active", True, False),
}


def _grant(namespace: str, subject: str, status: str, revoked: bool) -> str:
    return (
        "INSERT INTO loom.namespace_grants (org, namespace, subject, role, status,"
        " granted_at, granted_by, revoked_at, version) VALUES"
        f" ('{ORG}', '{namespace}', '{subject}', 'viewer', '{status}', now(), 'admin',"
        f" {'now()' if revoked else 'NULL'}, 1)"
    )


class _CH(LocalCH):
    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


@pytest.fixture(scope="module")
def ch() -> _CH:
    return _CH(
        ddl("namespaces"),
        ddl("sso_links"),
        ddl("namespace_grants"),
        *(_grant(namespace, *row[:3]) for namespace, row in _GRANTS.items()),
        # Another organization's person on the same name reads nothing here.
        _grant("col-service", "user:dana", "active", False).replace(f"'{ORG}'", "'globex'"),
    )


@pytest.mark.asyncio
async def test_no_reader_agrees_with_member_count(ch: _CH) -> None:
    names = [*_GRANTS, "col-no-grant"]
    counts = await grants.reader_counts(ORG, names, ch=ch)
    for namespace in names:
        read = _GRANTS.get(namespace, ("", "", False, False))[3]
        assert bool(counts.get(namespace)) is read, namespace
        members = await grants.member_count(ORG, [namespace], ch=ch)
        assert (members == (0, 0)) is not read, (namespace, members)


@pytest.mark.asyncio
async def test_a_lineage_is_read_when_any_of_its_names_is(ch: _CH) -> None:
    # The sum over a lineage, as `collections_without_reader` takes it.
    for lineage, read in (
        (["col-service", "col-pending", "col-revoked"], False),
        (["col-service", "col-group"], True),
    ):
        counts = await grants.reader_counts(ORG, lineage, ch=ch)
        assert (sum(counts.values()) > 0) is read, lineage
        assert (await grants.member_count(ORG, lineage, ch=ch) == (0, 0)) is not read, lineage


@pytest.mark.asyncio
async def test_no_name_makes_no_read() -> None:
    class _Refuses:
        async def query_all(self, *_: Any, **__: Any) -> Any:
            raise AssertionError("no statement is needed for no name")

    assert await grants.reader_counts(ORG, [], ch=_Refuses()) == {}  # type: ignore[arg-type]
