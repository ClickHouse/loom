"""`search.query` over a named set of namespaces keeps each section to its own limit: the
memory leg to `memory_search_fanout_max_namespaces` names besides the first, the
knowledge leg to `knowledge_search_max_namespaces`. A name past a leg's limit is on
that leg's coverage entry, `partial` with `fanout_limit`, and is no unread name.

Each case lowers a live setting for the whole deployment and restores it after, as
`test_context_pack_other_namespaces.py` does.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tests.integration._eventually import overrides_adopted_sync, wait_until
from tests.integration._resources import minted_identity

pytestmark = pytest.mark.usefixtures("ch_target_required")


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "named-cap")


@pytest.fixture
def lowered(control_plane_url: str, mint_test_token: Any) -> Iterator[Any]:
    """A callable that lowers a live setting deployment-wide; every setting it lowered
    is restored after the test."""
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="named-cap-operator")
    names: list[str] = []

    def setting(name: str, **body: Any) -> None:
        r = httpx.post(
            f"{control_plane_url}/v1/admin/settings.set",
            json={"name": name, **body},
            headers={"Authorization": f"Bearer {operator}"},
            timeout=30.0,
        )
        assert r.status_code == 200, r.text[:300]

    def lower(name: str, value: int) -> None:
        names.append(name)
        setting(name, value=value)
        overrides_adopted_sync()

    yield lower
    for name in names:
        setting(name, clear=True)
    if names:
        overrides_adopted_sync()  # every process serves the shipped values again


def _search(url: str, me: dict[str, str], names: list[str]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/search.query",
        json={
            "org": me["org"],
            "namespace": me["namespace"],
            "query": "retry budget",
            "namespaces": names,
            "coverage": "full",
        },
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:300]
    out = dict(r.json())
    assert "namespaces_skipped" not in out and "withheld" not in out
    return out


def _legs(out: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {leg["leg"]: leg for leg in out["coverage"]["legs"]}


def test_each_leg_reads_the_named_set_up_to_its_own_limit(
    control_plane_url: str, me: dict[str, str], lowered: Any
) -> None:
    """Fails when the memory leg reads past its own limit, the knowledge leg stops at
    the memory leg's, or a name past a limit is counted as unread."""
    tag = uuid.uuid4().hex[:6]
    names = [f"cap-{tag}-{i}" for i in range(5)]
    lowered("memory_search_fanout_max_namespaces", 2)

    def memory_cut() -> dict[str, Any] | None:
        out = _search(control_plane_url, me, names)
        return out if _legs(out)["memory"]["state"] == "partial" else None

    out = wait_until(memory_cut, max_wait=30.0, description="the memory limit to bind")
    memory, knowledge = _legs(out)["memory"], _legs(out)["knowledge"]
    assert (memory["reason"], memory["namespaces"]) == ("fanout_limit", names[3:])
    assert knowledge["state"] == "searched" and not knowledge.get("namespaces")
    assert out["namespaces_unread_count"] == 0

    lowered("knowledge_search_max_namespaces", 2)

    def knowledge_cut() -> dict[str, Any] | None:
        out = _search(control_plane_url, me, names)
        return out if _legs(out)["knowledge"]["state"] == "partial" else None

    out = wait_until(knowledge_cut, max_wait=30.0, description="the knowledge limit to bind")
    knowledge = _legs(out)["knowledge"]
    assert (knowledge["reason"], knowledge["namespaces"]) == ("fanout_limit", names[3:])
    assert out["namespaces_unread_count"] == 0
