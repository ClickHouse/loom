"""What a source worker profile's spec is proven to do, as an administrator approving or
assigning it reads it: from the newest qualification report of its digest stored on a
source of the caller's namespace (`conformance`). Reports are read in that namespace
alone, so no summary shows what another namespace's sources proved.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Final

from server.auth import sharing
from server.core.ch import query_tag
from server.knowledge.api.models_worker_setup import WorkerSpecDataSet, WorkerSpecSummary
from server.knowledge.app import conformance
from server.knowledge.app.catalog import DOCUMENTS_SET
from server.knowledge.domain import modes
from server.knowledge.domain.assigned_source import (
    AssignedSourceConfig,
    AssignedSourceRefused,
    decode_assigned_source,
)
from server.knowledge.domain.source_contract import DataSet, QualificationReport, parse_report
from server.knowledge.domain.sources import (
    NAMESPACE_ACCESS,
    KnowledgeSource,
    is_assigned,
    json_object,
)
from server.knowledge.store import sources as store

QUERY_TAG: Final = "worker_spec_summary"
# The worker readers that call a protocol server's tools; every other sends HTTP requests.
_TOOL_READERS: Final = frozenset({"mcp_mapped"})


async def spec_summaries(
    org: str, namespace: str, digests: Collection[str]
) -> dict[str, WorkerSpecSummary]:
    """{digest: summary} for each of `digests` a source of `namespace` holds a report of:
    the newest by its run time among the namespace's sources assigned that digest. A
    digest no source here holds a report of is left out."""
    wanted = frozenset(digests)
    if not wanted:
        return {}
    with query_tag(QUERY_TAG):
        assigned = {
            src.name: (src, config)
            for src in await store.list_sources(org, namespace)
            if (config := _config(src)) is not None and config.profile_digest in wanted
        }
        if not assigned:
            return {}
        states = await store.read_states(
            org, namespace, {name: src.source_id for name, (src, _) in assigned.items()}
        )
    newest: dict[str, tuple[QualificationReport, KnowledgeSource, AssignedSourceConfig]] = {}
    for name, (src, config) in assigned.items():
        detail = json_object(states.get(name, {}).get("detail", ""))
        report = parse_report(detail.get(conformance.REPORT_KEY))
        if report is None or report.spec_digest != config.profile_digest:
            continue
        held = newest.get(report.spec_digest)
        if held is None or report.ran_at > held[0].ran_at:
            newest[report.spec_digest] = (report, src, config)
    return {digest: _summary(*found) for digest, found in newest.items()}


def _config(src: KnowledgeSource) -> AssignedSourceConfig | None:
    if not is_assigned(src):
        return None
    try:
        return decode_assigned_source(src)[0]
    except AssignedSourceRefused:
        return None


def _summary(
    report: QualificationReport, src: KnowledgeSource, config: AssignedSourceConfig
) -> WorkerSpecSummary:
    """The summary of `report`, judged for the source `src` that stored it: whether its
    namespace is a team's and its copies are read by their lists set the ceiling."""
    caps = conformance.report_capabilities(report, config.profile_digest)
    declared = frozenset(word for word, state in caps.words.items() if state.declared)
    ceiling = modes.capability_ceiling(
        caps,
        DataSet(DOCUMENTS_SET, declared),
        team_namespace=src.credential_mode != "connected"
        and not sharing.is_personal(src.namespace),
        permissioned=src.access != NAMESPACE_ACCESS,
    ).name
    return WorkerSpecSummary(
        api_version=report.api_version,
        transport="mcp" if config.reader in _TOOL_READERS else "http",
        ceiling=ceiling,
        data_sets=[
            WorkerSpecDataSet(name=DOCUMENTS_SET, declared_words=sorted(declared), ceiling=ceiling)
        ],
        qualified_at=report.ran_at,
    )
