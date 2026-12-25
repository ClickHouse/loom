"""The MCP conformance suite's baselines say why Loom fails each entry, and excuse nothing
the suite checks of the core transport.

The suite fails a run on a failure its baseline leaves out and on a listed entry that now
passes (`tests/conformance/mcp/`). The scenarios of the session lifecycle, the stateless
revision, the standard headers, caching and `tools-list` are never listed whole; a check
of one is listed only when it is pinned here with its reason. The list is pinned beside
the suite's commit, so moving the commit means reading it again.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BASELINES = ROOT / "tests/conformance/mcp"
WORKFLOW = ROOT / ".github/workflows/mcp-conformance.yml"
REVISIONS = ("2025-11-25", "2026-07-28")

SUITE_COMMIT = "42652fa94e5797dab97380c765564ecb2d4ccbbe"
NEVER_BASELINED = frozenset(
    {
        "server-initialize",
        "server-session-lifecycle",
        "server-stateless",
        "http-header-validation",
        "caching",
        "tools-list",
    }
)
# The checks of those scenarios a baseline may list, each for its reason.
PINNED_CHECKS = frozenset(
    {
        # A session's DELETE closes its run; the id is not refused afterwards.
        "server-session-lifecycle:server-session-terminated-returns-404",
        # Both call a diagnostic tool of the suite's reference server that Loom does not
        # serve, and Loom answers a tool it does not serve with a tool error.
        "server-stateless:sep-2575-server-rejects-undeclared-capability",
        "server-stateless:sep-2575-missing-capability-http-400",
    }
)


def _baseline(revision: str) -> Path:
    return BASELINES / f"expected-failures-{revision}.yml"


def _entries(revision: str) -> list[str]:
    parsed = yaml.safe_load(_baseline(revision).read_text())
    assert set(parsed) <= {"server", "client"}
    entries = [entry for section in parsed.values() for entry in section]
    # A mapping is a space after the colon, which the suite refuses.
    assert all(isinstance(entry, str) for entry in entries), entries
    return entries


def test_the_workflow_runs_the_pinned_suite_at_each_revision_with_its_baseline() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow["env"]["CONFORMANCE_SHA"] == SUITE_COMMIT
    assert tuple(workflow["jobs"]["server"]["strategy"]["matrix"]["revision"]) == REVISIONS
    for revision in REVISIONS:
        assert _baseline(revision).is_file()


@pytest.mark.parametrize("revision", REVISIONS)
def test_every_entry_says_why(revision: str) -> None:
    lines = [line for line in _baseline(revision).read_text().splitlines() if line.strip()]
    listed = [line for line in lines if line.lstrip().startswith("- ")]
    assert listed
    for line in listed:
        entry, _, reason = line.partition(" # ")
        assert entry.strip().removeprefix("- ") and reason.strip(), line
    assert len(listed) == len(_entries(revision))


@pytest.mark.parametrize("revision", REVISIONS)
def test_no_entry_excuses_the_core_transport(revision: str) -> None:
    entries = _entries(revision)
    assert len(entries) == len(set(entries))
    for entry in entries:
        if entry.partition(":")[0] in NEVER_BASELINED:
            assert entry in PINNED_CHECKS, entry
