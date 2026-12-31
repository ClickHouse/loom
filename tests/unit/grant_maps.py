"""The cached view of the direct grants in a test's rows."""

from collections.abc import Mapping

import pytest

from server.core import grant_cache
from server.operations.base import Role, grant_rank


def install_grant_map(
    monkeypatch: pytest.MonkeyPatch, rows: Mapping[tuple[str, str, str], Role]
) -> None:
    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(
            ranks={
                ns: grant_rank(role.name.lower())
                for (tenant, ns, holder), role in rows.items()
                if tenant == org and holder == subject
            }
        )

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
