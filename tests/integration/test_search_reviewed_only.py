"""`memory.search` with `reviewed_only` against a real server: rows a person other than
their writer attested are served, on the first page and on later ones, and a row whose
review is revoked is not served by any search that starts after the revoke returned."""

from __future__ import annotations

import asyncio
import hashlib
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
        self.client = httpx.AsyncClient(timeout=180.0)

    async def call(self, op: str, token: str, *, tag: str = "", **body: Any) -> dict[str, Any]:
        """The answer to `op`; `tag` is the request id its statements carry in
        `system.query_log.log_comment`."""

        async def send() -> httpx.Response:
            return await self.client.post(
                f"{self.base}/v1/{op}",
                json={"org": self.org, **body},
                headers={"Authorization": f"Bearer {token}"}
                | ({"X-Request-Id": tag} if tag else {}),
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

    async def search(self, *, tag: str = "", **more: Any) -> dict[str, Any]:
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
        return await self.call("memory.search", self.writer, tag=tag, **body)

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


# not settings: the namespace's rows, of which one in a hundred is reviewed; the page
# asked for; and the searches measured, with the filter and without
ROWS = 1_000
PAGE = 10
SEARCHES = 5
# a search as a caller with no recipe sends it: every leg of the plan and the key-match arm
FULL = {"recipe": "", "search_mode": "bm25_hybrid", "top_k": PAGE}

_STATEMENTS = """
SELECT log_comment,
       has(tables, 'loom.memory_embeddings') AS leg,
       has(tables, 'loom.memory') AND position(query, 'verified_sha256') > 0
           AND position(query, 'PREWHERE (org, namespace, agent, user_id') > 0 AS heads,
       read_bytes, result_rows
FROM system.query_log
WHERE event_time > now() - INTERVAL 30 MINUTE AND type = 'QueryFinish'
  AND position(log_comment, {run:String}) > 0
"""


def _fact(key: str) -> str:
    """Words no other key's fact holds, so no row reads as another's restatement."""
    digest = hashlib.sha256(key.encode()).hexdigest()
    return " ".join(digest[i : i + 8] for i in range(0, 48, 8))


def _statements(ch_client: Any, run: str) -> dict[str, list[tuple[bool, bool, int, int]]]:
    """The statements of the searches tagged with `run`, by the search's tag: whether
    each is a leg's read of the search copies or a keyed read of the heads, the bytes it
    read and the rows it returned."""
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    by_tag: dict[str, list[tuple[bool, bool, int, int]]] = {}
    for comment, leg, heads, read_bytes, result_rows in ch_client.query(
        _STATEMENTS, parameters={"run": run}
    ).result_rows:
        tag = next(word for word in str(comment).replace("=", " ").split() if run in word)
        by_tag.setdefault(tag, []).append(
            (bool(leg), bool(heads), int(read_bytes), int(result_rows))
        )
    return by_tag


async def test_one_reviewed_row_in_a_hundred_fills_the_page(space: _Space, ch_client: Any) -> None:
    """`ROWS` rows on one topic, one in a hundred reviewed by another person and as many
    attested by the service account that wrote them. Fails when a filtered page is not
    full of reviewed rows or names a degraded part, when the legs of the filtered searches
    read more bytes than those of the unfiltered ones, or when a filtered search reads the
    heads of its pool more than once or of more rows than the pool holds."""
    keys = [f"billing_export_region_{n:05d}" for n in range(ROWS)]
    reviewed = set(keys[::100])
    # Rows the legs' narrowing keeps and the check drops: the pool is larger than the page.
    by_a_pipeline = keys[50::100]
    for start in range(0, ROWS, 1000):
        # Each row states its own fact: a restatement of another row is not written.
        entries = [
            {"memory_key": key, "value": f"The billing export of {_fact(key)} runs nightly."}
            for key in keys[start : start + 1000]
        ]
        wrote = await space.call(
            "memory.bulk_set", space.writer, namespace=NS, agent="exporter", entries=entries
        )
        assert all(row["version"] for row in wrote["written"]), wrote["written"][:3]
    for key in sorted(reviewed):
        row = await space.call(
            "memory.get", space.writer, namespace=NS, agent="exporter", memory_key=key
        )
        await space.review(str(row["memory_id"]))
    for key in by_a_pipeline:
        row = await space.call(
            "memory.get", space.writer, namespace=NS, agent="exporter", memory_key=key
        )
        await space.review(str(row["memory_id"]), by=space.writer)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE_S
    while True:
        out = await space.search(**FULL)
        dropped = out["retrieval_work"].get("review_filter_dropped")
        if len(out["results"]) == PAGE and dropped == len(by_a_pipeline):
            break
        assert loop.time() < deadline, (
            f"the attested rows' search copies never carried the flag: "
            f"{len(out['results'])} served, {dropped} dropped"
        )
        await asyncio.sleep(0.5)

    run = f"reviewed-{space.org[-8:]}"
    pools: dict[str, int] = {}
    for i in range(SEARCHES):
        out = await space.search(tag=f"{run}-filtered-{i}", **FULL)
        served = [h["memory_key"] for h in out["results"]]
        assert len(served) == PAGE and set(served) <= reviewed, served
        assert out["retrieval_work"]["review_filter_dropped"] == len(by_a_pipeline)
        # No statement of the filter failed: a leg's narrowing names a column its
        # statement reads, and the head read answered.
        notes = out.get("degraded") or []
        assert not [n for n in notes if "key_match" in n or "review_check" in n], notes
        # The key-match arm scored the pooled keys, by the statement that reads a column list.
        assert out["retrieval_work"].get("key_match_gate") == "pool_key", out["retrieval_work"]
        pools[f"{run}-filtered-{i}"] = int(out["retrieval_work"]["pool_top_k"])
        plain = await space.search(tag=f"{run}-plain-{i}", reviewed_only=False, **FULL)
        assert len(plain["results"]) == PAGE, [h["memory_key"] for h in plain["results"]]

    by_tag = _statements(ch_client, run)
    assert len(by_tag) == 2 * SEARCHES, sorted(by_tag)
    leg_bytes = {"filtered": 0, "plain": 0}
    for tag, statements in by_tag.items():
        leg_bytes[tag.split("-")[-2]] += sum(read for leg, _, read, _ in statements if leg)
        if tag in pools:
            # The pool's heads are read once, the dropped rows among them; a later read
            # is of the served page's rows.
            head_rows = sorted((rows for _, heads, _, rows in statements if heads), reverse=True)
            assert head_rows and PAGE < head_rows[0] <= pools[tag], (tag, head_rows, pools[tag])
            assert all(rows <= PAGE for rows in head_rows[1:]), (tag, head_rows)
    assert 0 < leg_bytes["filtered"] <= leg_bytes["plain"], leg_bytes
