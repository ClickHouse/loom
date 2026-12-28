"""What a source worker profile's spec is proven to do, as an administrator approving or
assigning it reads it: from the newest qualification report of its digest stored on a
source of the caller's namespace (`conformance`), the report of a revision a source
qualified beside its assigned spec included. Reports are read in that namespace alone,
so no summary shows what another namespace's sources proved.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
from typing import Any, Final

from server.core.ch import query_tag
from server.knowledge.api.models_worker_setup import WorkerSpecDataSet, WorkerSpecSummary
from server.knowledge.app import conformance, contract_view
from server.knowledge.domain import modes
from server.knowledge.domain.assigned_source import (
    AssignedSourceConfig,
    AssignedSourceRefused,
    decode_assigned_source,
)
from server.knowledge.domain.source_contract import QualificationReport, parse_report
from server.knowledge.domain.sources import KnowledgeSource, is_assigned, json_object
from server.knowledge.store import sources as store

QUERY_TAG: Final = "worker_spec_summary"
# The worker readers that call a protocol server's tools; every other sends HTTP requests.
_TOOL_READERS: Final = frozenset({"mcp_mapped"})


async def spec_summaries(
    org: str,
    namespace: str,
    digests: Collection[str],
    *,
    judged_on: KnowledgeSource | None = None,
) -> dict[str, WorkerSpecSummary]:
    """{digest: summary} for each of `digests` a source of `namespace` holds a report of:
    the newest by its run time among the reports of that digest on the namespace's
    assigned sources (`_reported`). A digest no source here holds a report of is left
    out. Each ceiling is judged for `judged_on`, the row an assignment preview would
    store, else for the source that stored the report: a source's access decides which
    rungs it may reach."""
    wanted = frozenset(digests)
    if not wanted:
        return {}
    with query_tag(QUERY_TAG):
        assigned = {
            src.name: (src, config)
            for src in await store.list_sources(org, namespace)
            if (config := _config(src)) is not None
        }
        if not assigned:
            return {}
        states = await store.read_states(
            org, namespace, {name: src.source_id for name, (src, _) in assigned.items()}
        )
    newest: dict[
        str, tuple[QualificationReport, KnowledgeSource, Mapping[str, Any], AssignedSourceConfig]
    ] = {}
    for name, (src, config) in assigned.items():
        stored = json_object(states.get(name, {}).get("detail", ""))
        for digest, detail in _reported(stored, config.profile_digest, wanted):
            report = parse_report(detail.get(conformance.REPORT_KEY))
            if report is None or report.spec_digest != digest:
                continue
            held = newest.get(digest)
            if held is None or report.ran_at > held[0].ran_at:
                newest[digest] = (report, src, detail, config)
    return {
        digest: _summary(report, src, detail, config, judged_on or src)
        for digest, (report, src, detail, config) in newest.items()
    }


def _reported(
    detail: Mapping[str, Any], assigned: str, wanted: Collection[str]
) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Each digest of `wanted` whose report a source's sync state `detail` may hold, with
    the state as that digest's spec reads it: the `assigned` spec's own, and the record of
    a revision the source qualified beside it as its approval would carry it into the
    assigned keys (`conformance.approved`), so a preview of the revision reads its report
    before the approval."""
    if assigned in wanted:
        yield assigned, detail
    record = detail.get(conformance.REVISION_RECORD_KEY)
    revision = record.get("digest") if isinstance(record, Mapping) else None
    if isinstance(revision, str) and revision in wanted:
        yield revision, conformance.approved(detail, revision)


def _config(src: KnowledgeSource) -> AssignedSourceConfig | None:
    if not is_assigned(src):
        return None
    try:
        return decode_assigned_source(src)[0]
    except AssignedSourceRefused:
        return None


def _summary(
    report: QualificationReport,
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    config: AssignedSourceConfig,
    judged_on: KnowledgeSource,
) -> WorkerSpecSummary:
    """The summary of `report`, which the source `src` stored in its sync state `detail`,
    its ceilings judged for the source `judged_on` as a source's card judges its mode
    (`contract_view`): each data set of the spec's contract `detail` holds, by the words
    the report proves, whether the namespace is a team's and whether the copies are read
    by their lists."""
    contract = contract_view.contract_of(src, detail, digest=report.spec_digest)
    flags = contract_view.mode_flags(judged_on)
    ceilings = [
        (ds, modes.capability_ceiling(contract.capabilities, ds, **flags))
        for ds in contract.data_sets
    ]
    return WorkerSpecSummary(
        api_version=report.api_version,
        transport="mcp" if config.reader in _TOOL_READERS else "http",
        ceiling=max((rung for _, rung in ceilings), key=modes.rung_key).name,
        data_sets=[
            WorkerSpecDataSet(name=ds.name, declared_words=sorted(ds.declared), ceiling=rung.name)
            for ds, rung in ceilings
        ],
        qualified_at=report.ran_at,
    )
