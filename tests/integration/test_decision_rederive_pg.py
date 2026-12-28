"""A version that loses a source but keeps another, under the Postgres authority. The
retries decision's v2, changed by design/b.md and stated again by design/c.md, is stripped
when a privacy removal takes b.md: while it waits the authority's memory head states
nothing, and once the decision_rederive worker states v2 again from c.md's words the head
states the restated version. No Postgres record head, field row or pending record publish
keeps the words b.md gave v2, and ClickHouse's copies of the head and of v2's record agree
with the authority.

Documents, mining, the removal, the cascade and the worker run in-process with the fleet
gates open, the model scripted for the re-derivation, in the `integration-postgres` job,
whose server and this process share the authority. Skips under the ClickHouse authority.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from server.core import pg
from server.memory.domain import decision_rederive as rd
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_WRITER
from tests.integration import _rederive as rx
from tests.integration import _versions as v
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org under the Postgres authority, with this process's client connected,
    the fake model chosen on purpose, the cascade on, every live server past the lineage
    and re-derivation marks, and the worker's pass reading this org alone."""
    from server.core.ch import get_client

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    pg.enabled() or pytest.skip("needs the Postgres authority")
    await get_client().connect()
    name = unique_org("rederivepg")
    rx.opened(monkeypatch, name)
    return name


@pytest.fixture
def model(org: str, monkeypatch: pytest.MonkeyPatch) -> rx.Restating:
    return rx.scripted(monkeypatch)


async def _postgres_texts(org: str, key: str) -> list[str]:
    """Every row Postgres holds of the key's decision records, as text: the extractor's
    record heads, their field rows, and the record, field and conflict rows the pending
    record publishes still owe ClickHouse."""
    from server.memory.store import pg_records

    heads = await pg_records.writer_heads(org, NS, [key], [SCHEMA_NAME], EXTRACTOR_WRITER)
    fields = await pg.fetch(
        "SELECT value_string FROM loom.record_fields WHERE org = $1"
        " AND record_id = ANY($2::uuid[])",
        org,
        [h.record_id for h in heads],
    )
    jobs = await pg.fetch(
        "SELECT payload::text AS payload FROM loom.jobs WHERE org = $1 AND kind = $2"
        " AND state IN ('ready', 'running')",
        org,
        pg_records.KIND,
    )
    texts = [h.record_json for h in heads] + [str(f["value_string"]) for f in fields]
    for job in jobs:
        records, field_rows, conflicts = pg_records.decode_payload(json.loads(job["payload"]))
        texts += [json.dumps(r, default=str) for r in (*records, *field_rows, *conflicts)]
    return texts


async def _head_agreed(org: str, key: str) -> str:
    """The value of the authority's memory head once ClickHouse's copy holds it."""
    from server.core.ch import get_client
    from server.memory.store import pg_memory

    ident = (org, NS, EXTRACTOR_AGENT, "-", "-", key)

    async def same() -> tuple[int, str] | None:
        head = (await pg_memory.heads_by_keys([ident]))[ident]
        row = await get_client().query_one(
            "SELECT version, value FROM loom.memory FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND agent = {agent:String} AND user_id = '-'"
            " AND session_id = '-' AND memory_key = {key:String}",
            {"org": org, "ns": NS, "agent": EXTRACTOR_AGENT, "key": key},
        )
        want = (int(head["version"]), str(head["value"]))
        return want if row and (int(row["version"]), str(row["value"])) == want else None

    # The pair, never the value alone: an empty value is what a waiting version states.
    got = await eventually(same, max_wait=30, description="ClickHouse to hold the head")
    assert got is not None
    return str(json.loads(got[1]))


async def _record_agreed(org: str, key: str, record_id: str) -> dict[str, Any]:
    """The record `record_id` as the authority's head holds it, once ClickHouse's copy
    read with FINAL holds the same version and fields."""
    from server.memory.store import pg_records

    async def same() -> dict[str, Any] | None:
        heads = await pg_records.writer_heads(org, NS, [key], [SCHEMA_NAME], EXTRACTOR_WRITER)
        head = next((h for h in heads if h.record_id == record_id), None)
        copy = (await v.records_of(org, NS, key)).get(record_id)
        if head is None or copy is None:
            return None
        record = json.loads(head.record_json)
        agreed = (int(copy["version"]), copy["record"]) == (int(head.version), record)
        return record if agreed else None

    got = await eventually(same, max_wait=30, description="ClickHouse to hold the record")
    assert got is not None
    return got


async def test_postgres_holds_no_word_of_a_stripped_version_and_states_it_once_restated(
    org: str, model: rx.Restating
) -> None:
    """Fails when, while v2 waits for its remaining source, the authority's memory head
    states any text or ClickHouse's copy of it or of v2's record differs from the
    authority's, or when a Postgres record head, field row or pending record publish
    keeps the words b.md gave v2, before or after the worker states v2 again; or when the
    head does not state the restated version once it is."""
    key = v.key()
    _v1, v2 = await rx.stated_twice(org, NS)
    counts = await rx.removed(org, NS)
    assert counts["versions_rederiving"] == 1 and counts["versions_purged"] == 0, dict(counts)
    (row,) = await rx.rows(org, NS)
    assert (row.record_id, row.state, row.released) == (v2, rd.PENDING, True)

    assert json.loads(await _head_agreed(org, key)) == ""
    stripped = await _record_agreed(org, key, v2)
    assert not any(stripped.get(f) for f in ("scenario", "reasoning", "outcome")), stripped
    assert [t for t in await _postgres_texts(org, key) if rx.FIVE_WORDS in t] == []

    result = await rx.run_pass()
    assert (result.done, result.errors, model.restated) == (1, [], 1)
    restated = await _record_agreed(org, key, v2)
    assert restated["outcome"] == rx.RESTATED
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v2
    assert json.loads(await _head_agreed(org, key)) == v.statement(recs[v2])
    assert [t for t in await _postgres_texts(org, key) if rx.STATED in t] == []
