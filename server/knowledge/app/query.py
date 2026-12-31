"""`knowledge.query`: a typed plan over the live snapshots of ingested datasets,
run as one read-only statement and returned with its receipt.

Each dataset is read at the snapshot its source's live document serves, which
the receipt names. A dataset whose schema needs a person's answer is refused
until a writer approves it, and a result over a dataset the extraction left
incomplete, or that rejected rows, says so. The statement runs under the
caller-shaped ceilings, as the read-only reader user where one is set: a plan
that needs more rows, time or memory fails rather than returning part of an
aggregate. Before the rows are released, each source must still serve the
snapshot read, so a snapshot replaced or erased while the statement ran is
never returned.

Facets and documents count the live readable items of the namespace without a snapshot.
"""

from __future__ import annotations

import json
from typing import Any

from server.core.ch import caller_shaped, own_write_reads
from server.core.errors import NotFoundError, PreconditionFailedError, ValidationError
from server.knowledge.api.models_query import (
    KnowledgeQueryInput,
    KnowledgeQueryOutput,
    QueryDataset,
    QueryReceipt,
    QueryResultColumn,
    QuerySnapshot,
)
from server.knowledge.app import copy_freshness, facet_reads, field_masking
from server.knowledge.app.datasets import json_value
from server.knowledge.domain import datasets as ds
from server.knowledge.domain import query as plan_domain
from server.knowledge.store import dataset_query
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import documents as documents_repo
from server.operations.reply_shape import ReplyResume

_NARROW = "a filter, fewer datasets, a join on a key that does not repeat"
# Keep the receipt to the fields of the dataset kind the plan names.
_FACET_KEYS = {"sources", "kinds", "fields"}
_SLOT_KEYS = {"source_uri", "dataset_id"}


def dataset_slot(d: QueryDataset) -> tuple[str, str]:
    """The source and dataset a slot dataset names."""
    # Set on every dataset here: `QueryDataset._kind_fields` requires both of a slot
    # dataset. Both callers separate live item counts before any slot read.
    assert d.source_uri is not None and d.dataset_id is not None
    return d.source_uri, d.dataset_id


def _plan(input: KnowledgeQueryInput) -> dict[str, Any]:
    """The plan the caller asked for, as the receipt names it: without org and namespace,
    the reply budget's fields, which shape the reply and not the plan, and the dataset
    fields of the other kind of plan."""
    omitted = {
        "dataset": _FACET_KEYS | {"kind"},
        "facets": _SLOT_KEYS,
        "documents": _FACET_KEYS | _SLOT_KEYS,
    }
    return input.model_dump(
        exclude={
            "org": True,
            "namespace": True,
            "datasets": {"__all__": omitted[input.datasets[0].kind]},
            **dict.fromkeys(ReplyResume.model_fields, True),
        }
    )


async def _live_versions(input: KnowledgeQueryInput, uris: list[str]) -> dict[str, int]:
    """Each source's live document version. A copy of an assigned source nobody
    verified within the bound is not read, nor a document the label condition leaves
    out: their datasets answer as those of a source with no live document. The withhold's
    tags read and the versions read take every row at an address whatever label columns
    it carries, so the request holds its store figures back by the target's scope and the
    org before them (`documents.judged_scope`)."""
    scope = await documents_repo.judged_scope(input.org, input.namespace)
    served = await copy_freshness.served(input.org, input.namespace, uris)
    versions = await documents_repo.live_versions(input.org, input.namespace, served)
    hidden = await documents_repo.label_hidden(
        input.org, input.namespace, list(versions), scope=scope
    )
    return {uri: version for uri, version in versions.items() if uri not in hidden}


async def _catalogs(
    input: KnowledgeQueryInput, versions: dict[str, int]
) -> dict[str, dict[str, Any]]:
    """Each alias's catalog row at its source's live document version."""
    out: dict[str, dict[str, Any]] = {}
    for d in input.datasets:
        uri, dataset_id = dataset_slot(d)
        missing = NotFoundError(f"no live dataset {dataset_id!r} of {uri!r}")
        version = versions.get(uri)
        if version is None:
            raise missing
        rows = await datasets_repo.at_version(
            input.org, input.namespace, uri, version, dataset_id=dataset_id
        )
        if not rows:
            # A publish of the source writes its document's new version, then deletes
            # the catalog rows of the one read: that is a change to retry, not a 404.
            now = await _live_versions(input, [uri])
            if now.get(uri) not in (None, version):
                raise PreconditionFailedError(
                    f"{uri!r} was published again as the query read it; run it again"
                )
            raise missing
        catalog = rows[0]
        if catalog["schema_state"] == "needs_clarification":
            asks = ds.asks(json.loads(catalog["clarifications"]))
            raise ValidationError(
                f"dataset {d.alias!r} needs its schema answered before it is calculated over"
                f" ({asks}): approve it with knowledge.dataset_approve"
            )
        out[d.alias] = catalog
    return out


async def _still_served(input: KnowledgeQueryInput, catalogs: dict[str, dict[str, Any]]) -> None:
    """Refuses unless every dataset is still served by the snapshot read: a
    publish or a retyping approval serves another and deletes the rows read
    without waiting, an erasure serves none. A metadata edit moves the
    document's version but keeps the snapshot, so it is not a change."""
    uris = sorted({dataset_slot(d)[0] for d in input.datasets})
    after = await _live_versions(input, uris)
    for d in input.datasets:
        uri, dataset_id = dataset_slot(d)
        now = after.get(uri)
        served = (
            await datasets_repo.at_version(
                input.org, input.namespace, uri, now, dataset_id=dataset_id
            )
            if now is not None
            else []
        )
        if not served or served[0]["snapshot_id"] != catalogs[d.alias]["snapshot_id"]:
            raise PreconditionFailedError(
                f"dataset {d.alias!r} changed while the query ran: the snapshot read no longer"
                " serves; run it again"
            )


def _snapshot(alias: str, c: dict[str, Any]) -> QuerySnapshot:
    return QuerySnapshot(
        alias=alias,
        source_uri=str(c["source_uri"]),
        dataset_id=str(c["dataset_id"]),
        revision=int(c["revision"]),
        snapshot_id=str(c["snapshot_id"]),
        row_count=int(c["row_count"]),
        rejected_rows=int(c["rejected_rows"]),
        complete=bool(c["complete"]),
        schema_state=str(c["schema_state"]),
    )


def _incomplete(s: QuerySnapshot) -> str:
    if not s.complete:
        return f"{s.alias}: the extraction left part of the table out (knowledge.dataset_get)"
    if s.rejected_rows:
        return f"{s.alias}: {s.rejected_rows} of the source's rows were rejected, so not counted"
    return ""


async def handle_knowledge_query(input: KnowledgeQueryInput) -> KnowledgeQueryOutput:
    plan = _plan(input)
    if any(d.kind == "documents" for d in input.datasets):
        return await facet_reads.count_documents(input, plan)
    if any(d.kind == "facets" for d in input.datasets):
        return await facet_reads.query(input, plan)  # which refuses a plan of any other dataset
    uris = sorted({dataset_slot(d)[0] for d in input.datasets})
    with own_write_reads():  # a dataset an ingest or approval just published is read
        versions = await _live_versions(input, uris)
    # A row may join several items, so no one item's values mask it. Refused over the
    # items the caller reads, before any dataset row: one it cannot read answers as absent.
    await field_masking.refuse_classed_items(
        input.org, [(input.namespace, uri) for uri in sorted(versions)], "knowledge.query"
    )
    with own_write_reads():
        catalogs = await _catalogs(input, versions)
    try:
        resolved = plan_domain.resolve(plan, catalogs)
    except ValueError as e:
        raise ValidationError(str(e)) from None
    sql, params = dataset_query.compile_plan(resolved, input.org, input.namespace)
    # The rows a publish just wrote, read where the catalog row naming them was.
    with own_write_reads(), caller_shaped(narrow=_NARROW):
        rows = await dataset_query.run(sql, params)
    with own_write_reads():  # released only while every snapshot read still serves
        await _still_served(input, catalogs)

    outputs = resolved.outputs
    truncated = len(rows) > input.limit
    rows = rows[: input.limit]
    snapshots = [_snapshot(d.alias, catalogs[d.alias]) for d in input.datasets]
    reasons = [r for r in (_incomplete(s) for s in snapshots) if r]
    return KnowledgeQueryOutput(
        columns=[QueryResultColumn(name=o.name, type=o.type) for o in outputs],
        rows=[[json_value(r[f"c{i}"]) for i in range(len(outputs))] for r in rows],
        row_ids=(
            [[int(r[f"r{i}"]) for i in range(len(snapshots))] for r in rows]
            if resolved.selected
            else []
        ),
        truncated=truncated,
        complete=not reasons,
        incomplete=reasons,
        receipt=QueryReceipt(
            snapshots=snapshots,
            plan=plan,
            sql=sql,
            params={k: plan_domain.param_text(v) for k, v in params.items()},
        ),
    )
