"""The migration suite's batched writer (`bench/content_scale_main.py`) against the ops it
stands in for, under the Postgres authority: a first write, a superseded version, a delete
and an upload written through `knowledge.add` and `knowledge.delete` under one org and by
the writer under another leave the same rows in every ClickHouse and Postgres table keyed
by org, the outbox, `content_keys` and the deliveries included, compared by every column
but those an org, a time or a fresh id sets (and the vector values, which the writer leaves
to its `Vectors`); after it no delivery is owed."""

from __future__ import annotations

import base64
import json
import uuid
from collections import Counter
from datetime import date, datetime
from typing import Any

import pytest

from bench import content_scale_main as cm
from server.core import pg
from server.core.ch import get_client
from server.embedding import get_embedder
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NAMESPACE = "docs"
TEXT = "".join(f"paragraph {k} of the plan holds these words and more.\n\n" for k in range(60))
# The windows the load landed of the superseded document: its first version is the text
# without the last of them.
LANDED = 3
# Columns an org, a write's time or a fresh id sets, and the vector values, among them the
# times a row's JSON holds as text.
VOLATILE = {
    "ingested_at",
    "created_at",
    "updated_at",
    "superseded_at",
    "committed_at",
    "first_committed_at",
    "at",
    "generation",
    "org",
    "version",
    "doc_version",
    "doc_id",
    "chunks_version",
    "version_id",
    "alias_key",
    "part_key",
    "record_id",
    "change_id",
    "id",
    "seq",
    "key",
    "wrap",
    "enc",
    "enc_listed",
    "embedding",
}
# The rows of a request, not of its documents: its audit row and the mentor's read of it.
REQUEST_TABLES = {"ch:audit_log", "ch:stored_advice"}
# ClickHouse's mirror of the Postgres namespace rows, which are compared.
MIRRORS = {"namespaces"}
# A table's rows of the org a comparison reads: of `events`, none of kind `budget_violation`,
# the transport's latency reading of a slow call, which an op on a busy host writes.
_ORG_ROWS = {"events": "org = {org:String} AND kind != 'budget_violation'"}
_CH_TABLES = (
    "SELECT c.table AS table, any(t.engine) AS engine, groupArray(c.name) AS cols "
    "FROM system.columns AS c INNER JOIN system.tables AS t "
    "ON t.database = c.database AND t.name = c.table "
    "WHERE c.database = currentDatabase() AND t.engine LIKE '%MergeTree%' "
    "AND c.type NOT LIKE '%AggregateFunction%' AND c.default_kind != 'EPHEMERAL' "
    "AND c.table IN ("
    "SELECT table FROM system.columns WHERE database = currentDatabase() AND name = 'org') "
    "GROUP BY c.table"
)
# The engines that keep every row, which a read takes without FINAL.
_PLAIN = {"MergeTree", "ReplicatedMergeTree", "SharedMergeTree"}
_PG_TABLES = (
    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_attribute a ON a.attrelid = c.oid WHERE n.nspname = 'loom' AND a.attname = 'org' "
    "AND c.relkind IN ('r', 'p') AND NOT a.attisdropped AND NOT c.relispartition"
)


def _value(v: Any) -> Any:
    """`v` as the comparison reads it: JSON parsed, times and ids as one placeholder."""
    if isinstance(v, str) and v[:1] in "{[":
        try:
            v = json.loads(v)
        except ValueError:
            return v
    if isinstance(v, dict):
        return tuple(sorted((k, _value(x)) for k, x in v.items() if k not in VOLATILE))
    if isinstance(v, (list, tuple)):
        return tuple(_value(x) for x in v)
    if isinstance(v, (datetime, date, uuid.UUID, bytes, memoryview)):
        return "<set>"
    return v


async def _rows(org: str) -> dict[str, Counter[Any]]:
    """Every row of `org` in each table keyed by org but a slow call's latency reading
    (`_ORG_ROWS`), the newest of each key in a table that keeps it, and the org's usage
    counts summed by unit, as their shards are drawn at random."""
    cell = get_client()
    out: dict[str, Counter[Any]] = {}
    for r in await cell.query_all(_CH_TABLES):
        if r["table"] in MIRRORS:
            continue
        final = "" if r["engine"] in _PLAIN else "FINAL"
        cols = ", ".join(f"`{c}`" for c in r["cols"])
        where = _ORG_ROWS.get(r["table"], "org = {org:String}")
        rows = await cell.query_all(
            f"SELECT {cols} FROM `{r['table']}` {final} WHERE {where}", {"org": org}
        )
        if rows:
            out[f"ch:{r['table']}"] = Counter(_value(dict(x)) for x in rows)
    for r in await pg.fetch(_PG_TABLES):
        table = str(r["relname"])
        if table == "org_usage_counts":
            sql = "SELECT unit, sum(n) AS n FROM loom.org_usage_counts WHERE org = $1 GROUP BY unit"
        else:
            sql = f'SELECT * FROM loom."{table}" WHERE org = $1'
        rows = await pg.fetch(sql, org)
        if rows:
            out[f"pg:{table}"] = Counter(_value(dict(x)) for x in rows)
    return out


async def test_the_batched_writer_leaves_the_rows_the_ops_leave(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pg.enabled() or pytest.skip("the migration suite writes under the Postgres authority")
    ops_org, writer_org = unique_org("twin-ops"), unique_org("twin-writer")
    token = mint_test_token(
        org=ops_org, namespaces=[NAMESPACE], roles=["writer"], subject=cm.WRITER
    )
    headers = {"Authorization": f"Bearer {token}"}
    async with _in_process.served(monkeypatch) as http:

        async def op(name: str, **body: Any) -> None:
            r = await http.post(
                f"/v1/{name}",
                json={"org": ops_org, "namespace": NAMESPACE, **body},
                headers=headers,
            )
            assert r.status_code == 200, (name, r.text[:500])

        await op("knowledge.add", source_uri="doc://first", title="doc://first", content=TEXT)
        cut = cm.last_window_cut(TEXT, LANDED)
        await op("knowledge.add", source_uri="doc://super", title="doc://super", content=cut)
        await op("knowledge.add", source_uri="doc://super", title="doc://super", content=TEXT)
        await op("knowledge.add", source_uri="doc://gone", title="doc://gone", content=TEXT)
        await op("knowledge.delete", source_uri="doc://gone")
        await op(
            "knowledge.add",
            source_uri="doc://up",
            title="doc://up",
            content=TEXT,
            original_bytes_b64=base64.b64encode(TEXT.encode()).decode(),
            blob_content_type=cm.UPLOAD_TYPE,
            original_filename="4.txt",
        )
        writer = cm.Writer(writer_org, get_embedder())
        docs = [
            cm.Doc(0, NAMESPACE, "doc://first", TEXT),
            cm.Doc(1, NAMESPACE, "doc://super", TEXT, kinds=frozenset({"superseded"})),
            cm.Doc(2, NAMESPACE, "doc://gone", TEXT, kinds=frozenset({"deleted"})),
            cm.Doc(4, NAMESPACE, "doc://up", TEXT, kinds=frozenset({"upload"})),
        ]
        written = await writer.write(
            NAMESPACE, docs, {"doc://super": LANDED}, cm.PlaceholderVectors()
        )
        ops, batched = await _rows(ops_org), await _rows(writer_org)

    assert written.documents == Counter({NAMESPACE: 4})
    assert written.kinds == Counter({"superseded": 1, "deleted": 1, "upload": 1})
    assert written.pending == 0
    assert {"pg:knowledge_heads", "pg:content_keys", "pg:governance_outbox"} <= set(ops)
    assert "pg:knowledge_deliveries" not in batched
    for table in sorted((set(ops) | set(batched)) - REQUEST_TABLES):
        assert ops.get(table) == batched.get(table), table
