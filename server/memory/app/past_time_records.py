"""memory.record.query at a past record time or about a world time.

The records are read from their version history (`loom.memory_record_versions`) by one
statement (`server.memory.store.record_query._build_record_query_at`): at a record time,
the records the query with no time field returned then; about a world time, the record
that applied then, one a logical key, or one a key and writer for a requirement,
hypothesis or experiment, whose records are each writer's own. Each item is the version
row chosen, never the record's current row; a decision version whose maker is the
extractor serves an empty maker, as every decision read does.

Under a label scope whose condition reads a label column (`LabelScope.reads_labels`: one
that leaves out a removal, or reads label sets of a derived shadow), the statement serves
only the records the request reads now (`record_query._read_now`): a record whose
current row the scope leaves out, or the key's active record when the request may not read
its writer's memory row, since a version written before that row took a removal lacks it,
is left out before the statement's LIMIT, so the page is that of a namespace that never
held the record. A scope whose condition reads no label column leaves out no record by
its label. Under any scope the statement leaves out, the same way, the record of a memory
whose row is `high` in any version (`record_query._not_high`). Under the Postgres
authority ClickHouse holds the versions delivered to it, so the page's records are then
judged by their writers' memory heads there (`record_query.served_by_authority`), as the
head check below drops a record: counted nowhere.

Two checks keep a removed record from coming back. An erasure deletes a record's version
history, so a finished one leaves nothing to read; one still running, or finished since
the read started, is found by the erasure fence, read after the content statement, and a
failed read of the ledger fails the request. The fence drops a record by its writer:
every record under an erasure of the namespace, a user erasure's user's, and under an
erasure of a person's words whose decisions reach the namespace the decision extractor's,
which that erasure purges where its decision quotes the person. The statement leaves
those writers' records out before its `LIMIT`, and runs again while the ledger read after
it holds one it did not leave out (`past_time.unfenced_read`), so they take no place on
the page and `truncated` counts none of them. About a world time the fence applies to the
record chosen in each line, as the label condition does: a fenced record that decides a
line gives it to no other record, so that line serves nothing while the erasure runs.
The head check then reads the current row of each record of the page: a record with no
current row, or with one tombstoned where the history's newest row is not (an erasure
stamped it in place), is dropped and counted nowhere. A redaction of a decision deletes
its record and that record's history, so nothing of it is read and no other record
stands in. Where the record history starts, which the coverage reports, is read over the
versions the request's label scope admits, of the records it reads now.

The read writes nothing.
"""

from __future__ import annotations

import json
import time
from typing import Any

from server.core import label_scope
from server.core.ch import (
    caller_shaped,
    decision_reads,
    get_client,
    sequential_reads,
    uncounted_in_request,
)
from server.core.ifc import copied_class
from server.core.past_time import (
    KIND_LEVELS,
    ONE_KIND,
    Gap,
    Instants,
    KindCoverage,
    ValidBasis,
    build_coverage,
    kind_coverage,
)
from server.core.read_envelope import Coverage
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordQueryOutput,
    MemoryRecordRow,
)
from server.memory.app import past_time
from server.memory.app.past_time import Fence, HistoryStart
from server.memory.app.record_admission import admit_record_read
from server.memory.domain.decision_people import served_record
from server.memory.domain.provenance import fenced_class
from server.memory.store.record_query import (
    _build_record_query_at,
    record_field_states,
    record_heads,
    record_history_start,
    served_by_authority,
)
from server.memory.store.rows import version_time
from server.settings import settings


def _withheld(row: dict[str, Any], fence: Fence, heads: dict[str, bool]) -> bool:
    """Whether the fence or the head check drops the record `row` was read for: the fence
    by the record's writer (`Fence.drops_writer`), as it drops a memory key. The statement
    left those records out already, but for a user id whose capital Python lowers and
    `lowerUTF8` keeps (`sql.unfenced_user_sql`)."""
    writer = (str(row["identity_agent"]), str(row["user_id"]), str(row["session_id"]))
    if fence.drops_writer(*writer):
        return True
    retired = heads.get(str(row["rid"]))
    return retired is None or (retired and not bool(row["retired_now"]))


def _item(row: dict[str, Any], states: dict[str, dict[str, str]], schema: str) -> MemoryRecordRow:
    """The version row as the read serves it, named by `schema`, the schema it was read by:
    a decision's maker as every decision read serves it (`served_record`), whatever the
    version stored."""
    try:
        record = json.loads(str(row.get("record_json") or "{}"))
    except json.JSONDecodeError:
        record = {}
    rid, later = str(row["rid"]), int(row["next_version"])
    record, field_states = served_record(schema, record, states.get(rid, {}))
    return MemoryRecordRow(
        record_id=rid,
        schema_name=schema,
        memory_key=str(row.get("memory_key") or ""),
        memory_id=str(row.get("mid") or ""),
        record=record,
        field_states=field_states,
        status=row["status"],
        valid_at=row.get("valid_at"),
        valid_to=row.get("valid_to"),
        version=str(int(row["version"])),
        recorded_at=version_time(int(row["version"])),
        valid_basis=row.get("valid_basis"),
        since=row["since"],
        superseded_at=version_time(later) if later else None,
        # The class of the version served; one written before records stored a class is
        # read as copied.
        source_class=copied_class(fenced_class(str(row.get("source_class") or ""))),
    )


def _coverage(
    instants: Instants, namespace: str, history: HistoryStart, items: list[MemoryRecordRow]
) -> Coverage:
    """What the answer covers: the record history against the time asked, `pending`
    inside the settle window, and under a world time how many items took their start
    from the time they were first written."""
    gaps: list[Gap] = []
    if history.after_asked:
        gaps.append(Gap(kind="memory", reason="before_retained_history"))
    if not instants.settled:
        gaps.append(Gap(kind="memory", reason="pending"))
    basis: ValidBasis | None = None
    if instants.world is not None:
        undated = sum(item.valid_basis == "first_write" for item in items)
        basis = ValidBasis(stated=len(items) - undated, first_write=undated)
        if undated:
            gaps.append(Gap(kind="memory", reason="date_not_stated", count=undated))
    others = [
        KindCoverage(kind=other, level="none", reason=ONE_KIND)
        for other in KIND_LEVELS
        if other != "memory"
    ]
    return build_coverage(
        instants,
        namespace=namespace,
        kinds=[kind_coverage("memory", retained_from=history.retained_from), *others],
        gaps=gaps,
        todays=["access"],
        retention_days=None,
        valid_basis=basis,
    )


async def _history_start(
    org: str,
    namespace: str,
    label: label_scope.LabelScope,
    record_ns: int,
    fence: Fence,
    *,
    held: bool,
) -> HistoryStart:
    """Whether the time asked is before the namespace's record history, and with
    `past_time_retained_from` where that history starts. `held` says the answer serves
    a record: the time asked is then inside the history, and without the setting no
    statement is sent. Otherwise one statement, uncounted in a request
    (`uncounted_in_request`), reads the oldest version of the namespace's records that
    `label` admits, of the records the request reads now, the records of the fenced users
    left out. A fence over the whole namespace answers as a history that holds nothing.
    The read waited at the delivery barrier before its first statement where it judges
    the writers' rows by their label (`admit_record_read`)."""
    dated = settings.past_time_retained_from
    if fence.whole or (held and not dated):
        return HistoryStart()
    # The statement reads past the versions of records the caller may not read.
    with uncounted_in_request():
        oldest = await record_history_start(org, namespace, label, sorted(fence.users))
    start = HistoryStart.of(oldest, record_ns)
    return start if dated else HistoryStart(after_asked=start.after_asked)


async def query_at(input: MemoryRecordQueryInput, instants: Instants) -> MemoryRecordQueryOutput:
    """The schema's records at `instants`, with what the answer covers. A store or a
    ledger that fails fails the request: there is no partial answer. While an erasure is
    unfinished, the statement is sent again without its records (`past_time.unfenced_read`)."""
    started_s = int(time.time())
    org, namespace, schema = input.org, input.namespace, input.schema_name
    label = await label_scope.scope(org, [namespace])
    # Built once before the read is admitted, so a malformed query answers its 400 before
    # any wait. The first reading sends it; a reading the fence holds writers for builds it
    # again without their records.
    first = _build_record_query_at(input, instants.record_ns, instants.world, label)
    await admit_record_read(org, namespace, label)

    async def read(users: list[str], extractor: bool) -> list[dict[str, Any]]:
        sql, params = (
            _build_record_query_at(
                input, instants.record_ns, instants.world, label, users, fenced_extractor=extractor
            )
            if users or extractor
            else first
        )
        # The statement judges the records by their writers' memory rows: a decision
        # statement. The caller's filters shape it: the caller-shaped ceilings apply.
        with sequential_reads(), caller_shaped(), decision_reads():
            return [dict(r) for r in await get_client().query_all(sql, params=params)]

    # A fence over the whole namespace drops every record, counted nowhere.
    read_rows, fence = await past_time.unfenced_read(
        org, namespace, started_s, read, what="the records"
    )
    rows = read_rows or []
    # Under the Postgres authority the writers' rows are judged by their heads there too.
    page = await served_by_authority(org, namespace, rows[: input.limit])
    pairs = [(str(r["memory_key"]), str(r["rid"])) for r in page]
    with sequential_reads():
        heads = await record_heads(org, namespace, schema, pairs) if pairs else {}
        served = [r for r in page if not _withheld(r, fence, heads)]
        kept = [str(r["rid"]) for r in served]
        states = await record_field_states(org, namespace, schema, kept) if kept else {}
        history = await _history_start(
            org, namespace, label, instants.record_ns, fence, held=bool(served)
        )
    items = [_item(r, states, schema) for r in served]
    return MemoryRecordQueryOutput(
        rows=items,
        truncated=len(rows) > input.limit,
        coverage=_coverage(instants, namespace, history, items),
    )
