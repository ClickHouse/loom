"""A document source registry row seeded where the server keeps it (an add needs a
reachable store to probe), the retirement state read back, whether a document is still
served, and a pending change of a source made due. ClickHouse fills the columns a seed
leaves out; under the Postgres authority the registry is a Postgres head
(`server/knowledge/store/pg_sources.py`), so the row ClickHouse stored is copied there."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core import pg
from server.knowledge.app.sources_boot import SOURCES
from server.knowledge.store import pg_sources
from tests.integration._payloads import _post
from tests.integration._resources import in_postgres

NAME = "design-decks"
CONFIG = {"folder_ids": ["1AbCdEfGhIjKlMnOp"], "include": ["slides"]}
# A terms attestation stored in a source's kind options: a Drive source that holds one
# keeps its copies as any source does, so it is not rolling and may mine decisions.
ATTESTED = {"terms_attestation": {"at": "2026-11-01T00:00:00+00:00", "sha256": "0" * 64}}

_STORED = (
    f"SELECT {', '.join(SOURCES.columns)} FROM loom.knowledge_sources FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}"
)


def assign_acknowledged(base: str, admin: str, body: dict[str, Any]) -> Any:
    """`knowledge.source.worker_assign` of `body` by the person `admin`, sending the
    acknowledgement of its readers that its preview asks for, if any: a source of a mapped
    spec needs one, and stores nothing without it."""
    shown = _post(base, admin, "knowledge.source.worker_assign_preview", body)
    assert shown.status_code == 200, shown.text[:300]
    ack = shown.json()["ack_hash"]
    sent = {**body, "collection_wide_ack": ack} if ack else body
    return _post(base, admin, "knowledge.source.worker_assign", sent)


def seed_source(
    ch: Any,
    org: str,
    ns: str,
    name: str = NAME,
    credential: str = "not-a-sealed-value",
    *,
    kind: str = "gdrive",
    kind_options: dict[str, Any] | None = None,
) -> None:
    """A source row of `kind` reading the folder `CONFIG` names, with `kind_options` when
    given (`ATTESTED`, say)."""
    options = {"options_json": json.dumps({"kind_options": kind_options})} if kind_options else {}
    put_source(
        ch,
        {
            "org": org,
            "namespace": ns,
            "name": name,
            # Its own id: Postgres keeps one source per (org, source_id).
            "source_id": str(uuid.uuid4()),
            "kind": kind,
            "config_json": json.dumps(CONFIG),
            "credential_enc": credential,
            "created_by": "alice",
            "active": True,
            **options,
        },
    )


def put_source(ch: Any, row: dict[str, Any]) -> None:
    """Register `row` ({column: value}) over its name's row, as a later version would."""
    ch.insert("loom.knowledge_sources", [list(row.values())], column_names=list(row))
    if not pg.enabled():
        return
    key = {"org": row["org"], "ns": row["namespace"], "name": row["name"]}
    stored = list(ch.query(_STORED, parameters=key).named_results())

    async def copy(conn: Any) -> None:
        async with conn.transaction():
            await conn.execute(
                f"DELETE FROM {pg_sources.TABLE} WHERE org = $1 AND namespace = $2 AND name = $3",
                *key.values(),
            )
            assert await pg_sources.copy(conn, stored) == 1, key

    in_postgres(copy)


def retirement(
    ch: Any, org: str, ns: str, columns: str = "active, credential_enc"
) -> list[tuple[Any, ...]]:
    """Each source row of the namespace as its `columns`, read where the server keeps it."""
    if pg.enabled():
        rows = in_postgres(
            lambda conn: conn.fetch(
                f"SELECT {columns} FROM {pg_sources.TABLE} WHERE org = $1 AND namespace = $2",
                org,
                ns,
            )
        )
    else:
        rows = ch.query(
            f"SELECT {columns} FROM loom.knowledge_sources FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": ns},
        ).result_rows
    return [tuple(r) for r in rows]


def live(url: str, token: str, org: str, ns: str, uri: str) -> bool:
    """Whether `knowledge.get` still serves the document at `uri`, unsuperseded."""
    got = _post(url, token, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri})
    assert got.status_code == 200, got.text[:300]
    body = got.json()
    return bool(body.get("found")) and not body.get("superseded")


def due_now(ch: Any, org: str, ns: str, name: str, change_id: str) -> None:
    """The change's hour has passed: a newer version of its row, due a minute ago."""
    rows = ch.query(
        "SELECT * FROM loom.knowledge_source_changes FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_name = {name:String} "
        "AND change_id = {id:String}",
        parameters={"org": org, "ns": ns, "name": name, "id": change_id},
    )
    row = dict(zip(rows.column_names, rows.result_rows[0], strict=True))
    row["deletes_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    row["version"] = int(row["version"]) + 1
    ch.insert("loom.knowledge_source_changes", [list(row.values())], column_names=list(row))
