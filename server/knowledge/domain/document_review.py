"""What an act on a document becomes: published, or refused because the document's text is
mirrored from a repository file.

`ROUTES` classifies every route that writes or removes a document (`knowledge.*` ops and
the internal writers named `internal:<name>`), and `NO_DOCUMENT_CHANGE` every other
`knowledge.*` op that is not read-only, with why it changes no document;
`tests/unit/test_document_review_routes.py` keeps each such op in exactly one of them.
Pure: `server.knowledge.app.document_rules.judge` hands in the document's owner.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR, SYNC_WORKER_ACTOR

# `refuse` routes change or remove a document without new text: `decide` publishes them
# on every owner
RouteOutcome = Literal["text_write", "per_entry", "refuse", "job", "exempt"]
# the outcomes that store new text: refused on a repository's document
TEXT_OUTCOMES = frozenset({"text_write", "per_entry", "job"})


@dataclass(frozen=True)
class Route:
    outcome: RouteOutcome
    ops: tuple[str, ...]  # registered op names, or "internal:<name>"
    says: str  # what the route answers on a document of each owner


ROUTES: tuple[Route, ...] = (
    Route(
        "text_write",
        ("knowledge.upsert", "knowledge.add"),
        "stores text at the address: refused on a repository's document (423 "
        "mirrored_from_repository), whose text is edited in its file and committed",
    ),
    Route(
        "per_entry",
        ("knowledge.bulk_add",),
        "as knowledge.upsert, entry by entry: a refused entry answers `refused`, the others "
        "proceed",
    ),
    Route(
        "job",
        ("knowledge.ingest",),
        "queues an extraction: on a repository's document the submit is refused (423 "
        "mirrored_from_repository) and queues nothing; a job queued earlier is judged again "
        "before its parse and under the claim at publish, and fails mirrored_from_repository",
    ),
    Route(
        "refuse",
        (
            "knowledge.update_metadata",
            "knowledge.delete",
            "knowledge.bulk_delete",
            "knowledge.move",
            "knowledge.restore",
            "knowledge.dedup_resolve",
            "knowledge.dataset_approve",
        ),
        "changes or removes a document without new text: allowed on a repository's document, "
        "whose next mirror pass writes its file's text again",
    ),
    Route(
        "exempt",
        (
            "knowledge.source.worker.put",
            "knowledge.source.worker.commit",
            "knowledge.source.worker.stored",
            "knowledge.source.worker.claim",
            "knowledge.source.remove",
            "knowledge.source.exclude",
            "instance.import",
            "internal:repo-documents",
            "internal:source-sync",
            "internal:rechunk",
            "internal:reindex",
            "internal:recheck-hidden",
            "internal:erasure",
            "internal:retention",
            "internal:namespace-delete",
        ),
        "the text's owner (a source, the repository mirror, an operator command, erasure, "
        "retention, namespace deletion) or a rewrite of the stored revision's own text: "
        "never refused",
    ),
)

_WRITES_NOTHING = (
    "writes no document: a report, a correction, a suite case or result, a gap draft, query "
    "history, a schema check"
)
_CONFIGURES = (
    "configures a source, a worker, an index or ingestion; the source's sync writer, exempt "
    "from review, writes its documents"
)
_READS = "reads only, behind a writer or admin role, an audit row or a model call"

NO_DOCUMENT_CHANGE: Mapping[str, str] = {
    **dict.fromkeys(
        (
            "knowledge.reports.submit",
            "knowledge.reports.update",
            "knowledge.reports.evidence",
            "knowledge.corrections.open",
            "knowledge.corrections.cancel",
            "knowledge.corrections.checkpoint",
            "knowledge.corrections.close",
            "knowledge.corrections.apply",
            "knowledge.suites.publish",
            "knowledge.suites.add_draft",
            "knowledge.suites.dismiss_drafts",
            "knowledge.suites.submit_results",
            "knowledge.gaps.draft",
            "knowledge.query_history.add",
            "knowledge.query_history.remove",
            "knowledge.schema_checks.set",
            "knowledge.schema_checks.run",
        ),
        _WRITES_NOTHING,
    ),
    **dict.fromkeys(
        (
            "knowledge.source.add",
            "knowledge.source.update",
            "knowledge.source.check",
            "knowledge.source.rotate",
            "knowledge.source.sync_now",
            "knowledge.source.worker_assign",
            "knowledge.source.push_configure",
            "knowledge.source.push_confirm",
            "knowledge.source.worker_approve",
            "knowledge.source.worker_enroll",
            "knowledge.source.worker_link",
            "knowledge.source.worker_unlink",
            "knowledge.source.worker_disconnect",
            "knowledge.source.worker_register",
            "knowledge.vector_search_set",
            "knowledge.ingest_cancel",
        ),
        _CONFIGURES,
    ),
    **dict.fromkeys(
        (
            "knowledge.dedup_list",
            "knowledge.synthesize",
            "knowledge.corrections.get",
            "knowledge.corrections.list",
            "knowledge.gaps.list",
            "knowledge.suites.get",
            "knowledge.suites.list",
            "knowledge.suites.results",
            "knowledge.reports.list",
            "knowledge.query_history.list",
            "knowledge.source.push_status",
            "knowledge.source.worker_profiles",
            "knowledge.source.worker_resources",
            "knowledge.source.worker_preview",
            "knowledge.source.worker_assign_preview",
        ),
        _READS,
    ),
}

# writers whose act is never refused: they own the text they write
EXEMPT_ACTORS: frozenset[str] = frozenset({SYNC_WORKER_ACTOR, REPO_DOCUMENTS_ACTOR})
# The writer of a hidden-text recheck's publish (`internal:recheck-hidden`): it stores the
# live revision's own text again, with the passages its original hid marked.
RECHECK_HIDDEN_ACTOR = "worker:recheck-hidden"

Decision = Literal["publish", "mirrored"]


@dataclass(frozen=True)
class Verdict:
    decision: Decision


_BY_NAME = {op: r for r in ROUTES for op in r.ops}


def route(name: str) -> Route:
    """The route `name` (an op or `internal:<name>`) is classified under; KeyError for one
    no route names."""
    return _BY_NAME[name]


def decide(route_name: str, *, actor: str, owner_kind: str) -> Verdict:
    """The verdict on `actor`'s act through `route_name` on a document whose text
    `owner_kind` owns: an exempt route or actor publishes; new text on a repository's
    document by anyone but the mirror is `mirrored`; anything else publishes."""
    r = route(route_name)
    if r.outcome == "exempt" or actor in EXEMPT_ACTORS:
        return Verdict("publish")
    if owner_kind == "repository" and r.outcome in TEXT_OUTCOMES:
        return Verdict("mirrored")
    return Verdict("publish")
