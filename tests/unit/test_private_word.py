"""*Private* is a note in a person's own namespace, and nothing else about a memory
(docs/features/namespaces-and-sharing.md#private-notes): a row nobody promoted is one of the
namespace's own rows, and no text promises a person that only they can read something of
theirs, since the organisation's admins read a namespace's rows too."""

from __future__ import annotations

import re

from tests.unit.tracked_files import ROOT, tracked

_TESTS = re.compile(r"\.test\.tsx?$|/test_[^/]+$")
# Between two words: a wrapped line, and the comment mark that opens the next one, or the
# quotes between two parts of one string.
_GAP = r"""(?:\s+(?:(?:#|//|\*)\s+)?|\s*"\s+f?"\s*)"""
_ROWS = rf"private{_GAP}(?:rows?|memor(?:y|ies)|cop(?:y|ies)|tiers?)\b"
# Not of a file's mode, of what an agent knows, or beside the admins who can too.
_ONLY_YOU = rf"only(?<!file only)(?<!directory only)(?<!`~/\.loom` only)(?<!facts only){_GAP}you\b(?! and\b[^.]*\badmins\b)"
TEXTS = {
    path: (ROOT / path).read_text()
    for path in tracked(
        "docs", "server", "sdk", "frontend/src", "integrations/claude-code-plugin/skills"
    )
    if path.endswith((".md", ".py", ".ts", ".tsx")) and not _TESTS.search(path)
}
# Where *private* is said of something that is not a memory: the start of a path, and of what.
NOT_A_MEMORY = {
    "docs/features/tracker/": "a record of a private repository",
    "docs/operations/upgrades.md": "a record of a private repository",
    "frontend/src/api/tracker.ts": "a record of a private repository",
    "frontend/src/flows/TrackerSourceDialogs.tsx": "a record of a private repository",
    "frontend/src/lib/trackerSources.ts": "a record of a private repository",
    "server/tracker/": "a record of a private repository",
    "docs/architecture/mcp-source-worker-boundary.md": "an owner-only source's copy",
    "docs/features/knowledge.md": "an owner-only source's copy",
    "docs/reference/configuration.md": "an owner-only source's copy",
    "docs/reference/status.md": "an owner-only source's copy",
    "server/knowledge/app/catalog_costs.py": "an owner-only source's copy",
    "server/knowledge/app/source_sync_worker.py": "an owner-only source's copy",
    "server/knowledge/domain/mcp_worker_source.py": "an owner-only source's copy",
    "server/settings/catalog.py": "an owner-only source's copy",
    "docs/architecture/provider-reconfiguration.md": "a table being rebuilt",
    "server/insights/store/provider_cleanup.py": "a table being rebuilt",
    "docs/architecture/read-receipts.md": "a row of the private store",
    "server/memory/store/read_receipts.py": "a row of the private store",
    "server/observability/events.py": "a row of the private store",
    "frontend/src/flows/namespaceSettings/GeneralTab.tsx": "a namespace that is not public",
    "server/identity/api/models_grants.py": "a namespace that is not public",
    "sdk/python/loom/cli_git_hook.py": "a file on the person's machine",
    "server/cli/_transcripts/sqlite_read.py": "a file on the person's machine",
}
# Who holds a grant on a document collection, a source or a place for documents.
DOCUMENT_SHARING = (
    # An own_mail upload gives the document the uploader's user label.
    "frontend/src/flows/FileIngest.tsx",
    "sdk/python/loom/knowledge.py",
    "frontend/src/flows/MoveDocumentsDialog.tsx",
    "frontend/src/flows/WorkerSourceAdd.tsx",
    "frontend/src/views/CollectionSharing.tsx",
    "docs/features/knowledge.md",
)


def _found(regex: str, skipped: tuple[str, ...]) -> list[str]:
    return [
        f"{path}: …{text[max(0, m.start() - 40) : m.end() + 40]}…"
        for path, text in TEXTS.items()
        if not path.startswith(skipped)
        for m in re.finditer(regex, text, re.IGNORECASE)
    ]


def test_no_unpromoted_row_is_called_private() -> None:
    assert not _found(_ROWS, tuple(NOT_A_MEMORY)), "write 'the namespace's own rows'"


def test_no_text_says_only_you() -> None:
    assert not _found(_ONLY_YOU, DOCUMENT_SHARING), (
        "drop 'only', or name the organisation's admins where they read it too"
    )
