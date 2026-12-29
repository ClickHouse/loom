"""What a worker profile's spec is proven to do, as `worker_profiles` and
`worker_assign_preview` show it: the newest qualification report of its digest on a
source of the caller's namespace, never another namespace's, its ceiling judged for the
source the caller sees. The registry and the sync states are in memory."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerQualification
from server.knowledge.app import conformance, worker_spec
from server.knowledge.domain import source_contract
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS, KnowledgeSource

ORG = "acme"
HOME = "team"
OTHER = "other-team"
DIGEST = "ab" * 32
NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


def _qualification(
    ran_at: str,
    *,
    digest: str = DIGEST,
    api_version: str = "2026-01",
    proven: tuple[str, ...] = ("listing",),
) -> KnowledgeSourceWorkerQualification:
    """A live report of `digest` that proves `proven`."""
    results: list[dict[str, Any]] = [
        {"word": word, "outcome": "proven", "fixture": "fixtures"}
        if word in proven
        else {"word": word, "outcome": "not_claimed"}
        for word in source_contract.WORDS
    ]
    return KnowledgeSourceWorkerQualification(
        spec_digest=digest,
        stage="live",
        api_version=api_version,
        results=results,
        ran_at=datetime.fromisoformat(ran_at),
    )


def _report(ran_at: str, **report: Any) -> str:
    """A sync state `detail` holding a live report (`_qualification`)."""
    stored = conformance.report_json(_qualification(ran_at, **report), now=NOW)
    return json.dumps({conformance.REPORT_KEY: stored})


def _row(
    name: str,
    *,
    index: int = 0,
    namespace: str = HOME,
    digest: str = DIGEST,
    reader: str = "http_mapped",
    access: str = NAMESPACE_ACCESS,
) -> KnowledgeSource:
    """The registry row of a source assigned `digest`."""
    return encode_assigned_source(
        org=ORG,
        namespace=namespace,
        name=name,
        source_id=f"11111111-2222-4333-8444-{index:012d}",
        worker_subject="sa:fleet:scout",
        registrant="sa:host",
        access=access,
        config=AssignedSourceConfig(
            version=1,
            reader=reader,
            ref="pages-1",
            generation=1,
            profile_digest=digest,
            selection="selected",
            changed_since=False,
            max_documents=2000,
            paused=False,
        ),
        items=(AssignedItem(id="page-1"),),
    )


class _Store:
    """The registry rows and sync states of every namespace; each read's namespace is
    kept in `reads`."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], list[KnowledgeSource]] = {}
        self.details: dict[tuple[str, str, str], str] = {}
        self.reads: list[tuple[str, str]] = []
        self.tags: list[str] = []

    def assign(
        self, name: str, *, namespace: str = HOME, digest: str = DIGEST, reader: str = "http_mapped"
    ) -> None:
        index = sum(len(rows) for rows in self.rows.values())
        row = _row(name, index=index, namespace=namespace, digest=digest, reader=reader)
        self.rows.setdefault((ORG, namespace), []).append(row)

    async def list_sources(self, org: str, namespace: str) -> list[KnowledgeSource]:
        self.reads.append((org, namespace))
        self.tags.append(ch.query_tag_var.get())
        return self.rows.get((org, namespace), [])

    async def read_states(
        self, org: str, namespace: str, sources: dict[str, str]
    ) -> dict[str, dict[str, str]]:
        self.reads.append((org, namespace))
        return {
            name: {"state_value": "", "detail": self.details[(org, namespace, name)]}
            for name in sources
            if (org, namespace, name) in self.details
        }


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    fake = _Store()
    monkeypatch.setattr(worker_spec, "store", fake)
    return fake


def _summaries(*digests: str, judged_on: KnowledgeSource | None = None) -> dict[str, Any]:
    return asyncio.run(worker_spec.spec_summaries(ORG, HOME, digests, judged_on=judged_on))


def test_the_newest_report_of_the_digest_in_the_namespace_is_shown(store: _Store) -> None:
    """Fails when an older report wins, another namespace is read, or the summary does
    not carry the report's version, run time and declared words."""
    store.assign("wiki")
    store.assign("handbook")
    store.details[(ORG, HOME, "wiki")] = _report("2026-03-01T10:00:00+00:00", api_version="1")
    store.details[(ORG, HOME, "handbook")] = _report("2026-03-05T10:00:00+00:00")

    summary = _summaries(DIGEST)[DIGEST]

    assert summary.api_version == "2026-01" and summary.transport == "http"
    assert summary.qualified_at == datetime(2026, 3, 5, 10, 0, tzinfo=UTC)
    (data_set,) = summary.data_sets
    assert data_set.name == "documents" and data_set.declared_words == ["listing"]
    assert data_set.ceiling == summary.ceiling
    assert {namespace for _, namespace in store.reads} == {HOME}
    assert store.tags == [worker_spec.QUERY_TAG]


def test_another_namespaces_report_is_never_read(store: _Store) -> None:
    """Fails when a report of the same digest stored in a namespace the caller did not
    name answers for it: a summary would show what another tenant's source proved."""
    store.assign("wiki", namespace=OTHER)
    store.details[(ORG, OTHER, "wiki")] = _report("2026-03-05T10:00:00+00:00")
    assert _summaries(DIGEST) == {}
    assert store.reads == [(ORG, HOME)]


def test_a_digest_without_its_own_report_has_no_summary(store: _Store) -> None:
    """Fails when a source with no report, or with a report of the digest it was assigned
    before, answers for the digest."""
    other = "cd" * 32
    store.assign("wiki")
    store.assign("handbook", digest=other)
    store.details[(ORG, HOME, "handbook")] = _report("2026-03-05T10:00:00+00:00", digest=DIGEST)
    assert _summaries(DIGEST, other) == {}
    assert _summaries() == {}


def test_a_tool_reader_reads_over_the_protocol(store: _Store) -> None:
    store.assign("wiki", reader="mcp_mapped")
    store.details[(ORG, HOME, "wiki")] = _report("2026-03-05T10:00:00+00:00")
    assert _summaries(DIGEST)[DIGEST].transport == "mcp"


def test_a_previews_ceiling_is_judged_for_the_source_it_previews(store: _Store) -> None:
    """Fails when a preview of a mirrored assignment shows the ceiling of the
    namespace-access source that stored the report: a copy of a mirrored source's items
    needs `document_permissions`, which the report does not prove."""
    store.assign("wiki")
    store.details[(ORG, HOME, "wiki")] = _report(
        "2026-03-05T10:00:00+00:00", proven=("listing", "service_auth")
    )
    assert _summaries(DIGEST)[DIGEST].ceiling == "rolling"

    previewed = _row("notes", index=9, access=MIRRORED_ACCESS)
    summary = _summaries(DIGEST, judged_on=previewed)[DIGEST]
    assert summary.ceiling == "none" and summary.data_sets[0].ceiling == "none"
    assert summary.data_sets[0].declared_words == ["listing", "service_auth"]


def test_a_revisions_report_answers_for_its_digest_before_its_approval(store: _Store) -> None:
    """Fails when the report of a revision a source qualified beside its assigned spec
    does not answer for the revision's digest, so an admin who previews assigning the
    revision sees no summary until the approval, or answers for the assigned digest."""
    revision = "cd" * 32
    store.assign("wiki")
    qualified = _qualification("2026-03-05T10:00:00+00:00", digest=revision, api_version="2")
    detail, status = conformance.revision_recorded(
        {},
        qualified,
        digest=revision,
        contract=None,
        pattern=None,
        check=None,
        now=NOW,
        claimed_at=NOW,
    )
    assert status == "stored_revision"
    store.details[(ORG, HOME, "wiki")] = json.dumps(detail)

    summaries = _summaries(DIGEST, revision)

    assert list(summaries) == [revision]
    summary = summaries[revision]
    assert summary.api_version == "2" and summary.transport == "http"
    assert summary.qualified_at == datetime(2026, 3, 5, 10, 0, tzinfo=UTC)
    assert summary.data_sets[0].declared_words == ["listing"]
