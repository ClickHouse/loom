"""Copies past their source's recheck age, read against the stores: the age is an option
of the source's stored row, which the read plan reads, and a fetch and a search ask the
source live before they serve a copy. The copy its source admits is served, the one its
source denies is absent and counted nowhere, and the one its source gives no answer for
is absent and counted `recheck_unavailable` in the search's coverage. The registry, the
mirrors, their listings and the copies are rows in the stores; the sources' live answers
are a fake in this process."""

from __future__ import annotations

import dataclasses
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

# The subject of the admin, the owner of each namespace it registers.
ADMIN = "survey-admin"
QUERY = "harbour survey of the breakwater buoys"
# Each source's live answer, by its name. A namespace binds its one mirror, so each
# source is the one source of its own namespace.
ANSWERS = ("admits", "denies", "silent")
# The copies' listings started past the age and within the bound a list is read within.
AGE_S = 60
LISTED = timedelta(minutes=5)


async def test_a_copy_past_its_sources_recheck_age_is_served_once_the_source_admits_it(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import set_query_tag
    from server.core.fresh import Fresh, FreshItem, FreshUnavailable
    from server.knowledge.domain.access_list import AccessList
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import mirrors, sources
    from server.live.app import fresh
    from server.main import app
    from server.settings import settings
    from tests.integration import _mirrored_copy

    set_query_tag("test.source_recheck")
    org = unique_org("source-recheck")
    person = f"reader-{uuid.uuid4().hex[:6]}@example.com"
    monkeypatch.setattr(settings, "auth_required", True)
    asked: list[str] = []

    async def verify(
        item: FreshItem, reach: Any, *, deadline: float, **_: Any
    ) -> Fresh | FreshUnavailable:
        asked.append(item.source_name)
        # As the broker ends a leg it has no time for: a deadline bound by the request's
        # budget, shorter than any search reserve, would withhold every copy.
        if time.monotonic() >= deadline:
            return FreshUnavailable(reason="deadline")
        if item.source_name == "silent":
            return FreshUnavailable(reason="rate_limited")
        return Fresh(
            read_at=datetime.now(UTC),
            changed=False,
            state="present" if item.source_name == "admits" else "no_access",
        )

    monkeypatch.setattr(fresh, "verify", verify)
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject=ADMIN
    )
    reader = mint_test_token(
        org=org,
        namespaces=[f"survey-{name}" for name in ANSWERS],
        roles=["viewer"],
        subject=person,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    fetched: dict[str, dict[str, Any]] = {}
    found: dict[str, dict[str, Any]] = {}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
        ) as client:

            async def call(token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
                response = await client.post(
                    f"/v1/{op}", headers={"Authorization": f"Bearer {token}"}, json=body
                )
                assert response.status_code == 200, response.text[:500]
                return dict(response.json())

            for name in ANSWERS:
                namespace = f"survey-{name}"
                await call(
                    admin,
                    "namespace.register",
                    {"org": org, "namespace": namespace, "owner_email": ADMIN},
                )
                # The sync's own copy, which the source's live reader reads again.
                copy = await _mirrored_copy.install(
                    org,
                    namespace,
                    f"The {QUERY} that the {name} source holds.",
                    AccessList(owner=person),
                    embed=QUERY,
                    name=name,
                    actor=SYNC_WORKER_ACTOR,
                    metadata={"source_kind": "gdrive", "source_name": name},
                )
                src = await sources.get_source(org, namespace, name)
                assert src is not None and src.credential_mode == "shared"
                await sources.insert_source(dataclasses.replace(src, recheck_after_s=AGE_S))
                await mirrors.record_listing(
                    org, copy.mirror, copy.source, name, datetime.now(UTC) - LISTED
                )
                scope = {"org": org, "namespace": namespace}
                fetched[name] = await call(
                    reader, "knowledge.get", {**scope, "source_uri": copy.public_uri}
                )
                found[name] = await call(
                    reader,
                    "knowledge.search",
                    {
                        **scope,
                        "query": QUERY,
                        "search_mode": "semantic",
                        "namespace_scope": "this",
                        "coverage": "full",
                    },
                )

    # Each source asked once by its fetch and once by its search.
    assert asked == [name for name in ANSWERS for _ in range(2)]
    assert {name: answer["found"] for name, answer in fetched.items()} == {
        "admits": True,
        "denies": False,
        "silent": False,
    }
    assert "the admits source" in fetched["admits"]["content"]
    assert {name: len(answer["results"]) for name, answer in found.items()} == {
        "admits": 1,
        "denies": 0,
        "silent": 0,
    }
    assert "the admits source" in found["admits"]["results"][0]["content"]
    assert {name: answer["coverage"]["withheld"] for name, answer in found.items()} == {
        "admits": {},
        "denies": {},
        "silent": {"recheck_unavailable": 1},
    }
