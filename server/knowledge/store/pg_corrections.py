"""The corrections under the Postgres authority: loom.corrections in Postgres, one row per
correction, its head (schemas/pg_migrations/134_corrections.sql), beside the ClickHouse
table of the same name (`server/knowledge/store/corrections.py`). These are the statements
of the correction writers and of the first boot's copy of the ClickHouse heads; no op
writes the table yet.

The writes and the row codec are those of every head table (`pg_heads.HeadTable`): a
correction's first version is an insert that an open of the same attempt meets as a
primary-key conflict, and every later version replaces the head under the version it was
read at. Neither takes a lock: its caller runs it in a transaction that holds the org's
corrections lock shared (`pg.CORRECTIONS_LOCK_KEY`), which each transaction of the erasure
step `pg_corrections.delete` holds alone. The canceller's and the reviewer's words (`WORDS`)
are stored as json.dumps of their text; `inputs`, `limits`, `stages`, `plan` and `outcomes`
are stored as the JSON text the writer gives, which `plan_sha256` is taken over.
`person_keys` is computed from the columns a user erasure reads
(`corrections.row_person_keys`).
"""

from __future__ import annotations

from typing import Any

from server.core import pg
from server.knowledge.domain.corrections import row_person_keys
from server.knowledge.store.pg_heads import HeadTable

TABLE = "loom.corrections"
KEY = ("org", "namespace", "correction_id")
# The ClickHouse table's columns, in its order (`corrections.COLUMNS`, which a unit test
# ties to this): what a write stores and a read answers.
COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "correction_id",
    "version",
    "attempt",
    "opened_by",
    "people",
    "report_ids",
    "run_id",
    "inputs",
    "limits",
    "max_idle_s",
    "state",
    "result",
    "reason",
    "stages",
    "cost_usd",
    "plan",
    "plan_sha256",
    "plan_state",
    "plan_items",
    "applied_items",
    "outcomes",
    "decided_by",
    "decision_reason",
    "actor",
    "source_class",
    "opened_at",
    "updated_at",
)
# The canceller's and the reviewer's words, stored as json.dumps of their text.
WORDS = frozenset({"reason", "decision_reason"})
# The columns that are not text. The integers are UInt64, UInt32 and UInt8 in ClickHouse.
_TYPES = {
    "version": "bigint",
    "attempt": "bigint",
    "people": "text[]",
    "report_ids": "text[]",
    "max_idle_s": "bigint",
    "cost_usd": "double precision",
    "plan_items": "smallint",
    "applied_items": "smallint",
    "opened_at": "timestamptz",
    "updated_at": "timestamptz",
}
HEADS = HeadTable(TABLE, KEY, COLUMNS, words=WORDS, types=_TYPES, person_keys=row_person_keys)
refuse_unstorable = HEADS.refuse_unstorable
copyable = HEADS.copyable
insert_new = HEADS.insert_new
update_at_version = HEADS.update_at_version
latest = HEADS.latest
copied = HEADS.copied
copy_columns = HEADS.copy_columns
copy = HEADS.copy

# The newest attempt of an id base: a range of the primary key.
_NEWEST_ATTEMPT = (
    f"SELECT {', '.join(COLUMNS)} FROM {TABLE} WHERE org = $1 AND namespace = $2 "
    "AND correction_id >= $3 AND correction_id < $4 ORDER BY correction_id DESC LIMIT 1"
)


async def newest_attempt(
    org: str, namespace: str, base: str, base_end: str
) -> dict[str, Any] | None:
    """The head of the newest attempt whose id is in [`base`, `base_end`), or None when
    the range holds none."""
    bound = (org, namespace, base, base_end)
    if pg.unstorable(bound):
        return None
    row = await pg.fetchrow(_NEWEST_ATTEMPT, *bound)
    return None if row is None else HEADS.out(row)
