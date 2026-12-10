"""`memory.search` with `reviewed_only` against a real server: rows a person other than
their writer attested are served, on the first page and on later ones, and a row whose
review is revoked is not served by any search that starts after the revoke returned."""

from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

NS = "reviewed"
TOPIC = "The billing export runs nightly and writes one file per region"
# not a setting: how long the test waits for the search copy of a write or an attestation
SETTLE_S = 60.0


class _Space:
    """One org's namespace, a service account that writes and a person who reviews."""

    def __init__(self, base: str, mint: Any) -> None:
        self.base = base
        self.org = unique_org("reviewed-only")
        self.writer = mint(org=self.org, namespaces=[NS], subject="exporter")
        self.reviewer = mint(
            org=self.org, namespaces=[NS], subject="ada@loom.test", is_service_account=False
        )
        self.client = httpx.AsyncClient(timeout=60.0)

    async def call(self, op: str, token: str, **body: Any) -> dict[str, Any]:
        async def send() -> httpx.Response:
            return await self.client.post(
                f"{self.base}/v1/{op}",
                json={"org": self.org, **body},
                headers={"Authorization": f"Bearer {token}"},
            )

        answer = await past_rate_limit(send)
        assert answer.status_code == 200, (op, answer.status_code, answer.text[:300])
        return dict(answer.json())

    async def write(self, key: str, text: str) -> str:
        row = await self.call(
            "memory.set", self.writer, namespace=NS, agent="exporter", memory_key=key, value=text
        )
        return str(row["memory_id"])

    async def review(self, memory_id: str, *, revoke: bool = False, by: str = "") -> None:
        answer = await self.call(
            "memory.verify", by or self.reviewer, memory_id=memory_id, revoke=revoke
        )
        assert answer["found"] and answer["changed"], answer

    async def search(self, **more: Any) -> dict[str, Any]:
        body = {
            "namespace": NS,
            "agent": "exporter",
            "query": TOPIC,
            "recipe": "fast",
            "auto_touch": False,
            "namespace_scope": "this",
            "reviewed_only": True,
            **more,
        }
        return await self.call("memory.search", self.writer, **body)

    async def served(self, want: set[str], **more: Any) -> dict[str, Any]:
        """The first filtered search that serves exactly `want`; fails after `SETTLE_S`."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLE_S
        while True:
            out = await self.search(**more)
            keys = {h["memory_key"] for h in out["results"]}
            if keys == want:
                return out
            work = out.get("retrieval_work") or {}
            assert loop.time() < deadline, (
                f"served {sorted(keys)}, want {sorted(want)}; "
                f"dropped {work.get('review_filter_dropped')}, degraded {out.get('degraded')}"
            )
            await asyncio.sleep(0.2)


@pytest.fixture
async def space(control_plane_url: str, mint_test_token: Any) -> Any:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs the server's ClickHouse")
    space = _Space(control_plane_url, mint_test_token)
    yield space
    await space.client.aclose()


async def test_only_rows_another_person_attested_are_served_and_the_field_is_applied(
    space: _Space,
) -> None:
    """Fails when a row nobody attested, a row a service account attested or an edited
    row is served, when a reviewed row is missing, or when the server ignores the field."""
    ids = {
        key: await space.write(key, f"{TOPIC} ({key}).")
        for key in ("reviewed", "unattested", "by-a-pipeline", "edited")
    }
    await space.review(ids["reviewed"])
    await space.review(ids["edited"])
    await space.review(ids["by-a-pipeline"], by=space.writer)
    await space.call(
        "memory.set",
        space.writer,
        namespace=NS,
        agent="exporter",
        memory_key="edited",
        value=f"{TOPIC}, and one more for the totals.",
    )
    out = await space.served({"reviewed"})
    assert "reviewed_only" not in (out.get("ignored_args") or [])
    assert all(h["source"] == "fact" for h in out["results"])
    # The same search without the field serves all four rows.
    plain = await space.search(reviewed_only=False)
    assert {h["memory_key"] for h in plain["results"]} >= set(ids)


async def test_a_review_revoked_while_searches_run_is_never_served_after_it(
    space: _Space,
) -> None:
    """Twenty searches, later pages included, while one row's review is revoked. Fails
    when a call that began after the revoke returned serves the row, or when no call
    before the revoke served it."""
    keys = [f"export-{i}" for i in range(6)]
    ids = {key: await space.write(key, f"{TOPIC} (run {key}).") for key in keys}
    for memory_id in ids.values():
        await space.review(memory_id)
    await space.served(set(keys), top_k=10)
    target = keys[2]
    loop = asyncio.get_running_loop()
    calls: list[tuple[float, set[str]]] = []  # when each call began, and the keys it served

    async def walk() -> None:
        """One search and every later page of it."""
        page = ""
        for _ in range(len(keys)):
            began = loop.time()
            out = await space.search(top_k=2, paging=True, **({"page": page} if page else {}))
            calls.append((began, {h["memory_key"] for h in out["results"]}))
            page = out.get("next_page") or ""
            if not page:
                return

    before = [asyncio.create_task(walk()) for _ in range(10)]
    await space.review(ids[target], revoke=True)
    revoked = loop.time()
    after = [asyncio.create_task(walk()) for _ in range(10)]
    await asyncio.gather(*before, *after)

    assert len(calls) >= 20
    late = [served for began, served in calls if began > revoked]
    assert late and not any(target in served for served in late)
    # The other rows are still served, on first pages and on later ones.
    assert set().union(*late) == set(keys) - {target}
