"""The worklist's lister of open problem reports: the count is the knowledge plane's
one open-report count, the list is the oldest filed first under the limit, an entry
names an id, a kind, a state and a time and no word of the report, and a document's
address is named only for a document of the namespace itself that it still holds. The
statements run against ClickHouse in tests/integration/test_namespace_worklist.py."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.reports import OPEN_STATES
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import reports as reports_store
from server.memory.app import worklist as worklist_app
from server.memory.domain.worklist import KINDS, Caller, Entry
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH
from tests.unit.withheld_copies import withhold

FILED = datetime(2026, 1, 5, 9, 30)
ADMIN = Caller("admin", "ann")
# What a report holds that no entry may carry.
WORDS = {
    "problem": "The refund window is fourteen days, not thirty.",
    "suggested_correction": "Say fourteen days.",
    "reporter": "reporter@example.com",
    "assignee": "maintainer@example.com",
    "reason": "Checked against the policy page.",
    "reason_by": "lead@example.com",
}


def _report(n: int, **over: Any) -> dict[str, Any]:
    """One open report as the list statement answers it, every column."""
    row: dict[str, Any] = dict.fromkeys(reports_store.COLUMNS, "")
    row |= {
        "org": "o",
        "namespace": "n",
        "report_id": f"r-{n}",
        "version": 1,
        "kind": "incorrect",
        "state": "open",
        "target_kind": "memory",
        "target_key": f"policy/{n}",
        "target_version": 7,
        "created_at": FILED + timedelta(hours=n),
        "updated_at": FILED + timedelta(days=9 - n),
        **WORDS,
    }
    return row | over


class _Reads:
    """The store reads the lister makes, each recorded with its arguments."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.known: set[str] = set()
        self.counted: list[tuple[str, str]] = []
        self.listed: list[dict[str, Any]] = []
        self.checked: list[list[str]] = []
        self.count_error: Exception | None = None
        monkeypatch.setattr(reports_store, "open_counts", self._open_counts)
        monkeypatch.setattr(reports_store, "list_reports", self._list_reports)
        monkeypatch.setattr(documents_repo, "known_uris", self._known_uris)

    async def _open_counts(self, org: str, namespace: str) -> dict[str, Any]:
        self.counted.append((org, namespace))
        if self.count_error is not None:
            raise self.count_error
        kinds = [r["kind"] for r in self.rows]
        counts = {kind: kinds.count(kind) for kind in ("missing", "incorrect", "outdated")}
        return {**counts, "oldest_at": min((r["created_at"] for r in self.rows), default=None)}

    async def _list_reports(self, org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        self.listed.append({"org": org, "namespace": namespace, **kw})
        return self.rows[: kw["limit"]]

    async def _known_uris(self, org: str, namespace: str, source_uris: list[str]) -> set[str]:
        assert (org, namespace) == ("o", "n")
        self.checked.append(source_uris)
        return self.known & set(source_uris)


def _read(limit: int = 10) -> tuple[int, bool, list[Entry]]:
    return asyncio.run(knowledge_worklist.open_reports("o", "n", limit, ADMIN))


def test_limit_zero_counts_and_lists_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the list statement or the document read runs for a count."""
    reads = _Reads(monkeypatch, [_report(n) for n in range(3)])
    assert _read(0) == (3, False, [])
    assert (reads.counted, reads.listed, reads.checked) == ([("o", "n")], [], [])


def test_the_list_reads_the_three_waiting_states_oldest_first_under_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the list asks for another state, another order or more rows than the
    limit, or when the count is taken from the listed rows."""
    reads = _Reads(monkeypatch, [_report(n) for n in range(5)])
    total, capped, entries = _read(2)
    assert (total, capped) == (5, False)
    assert [e.ref for e in entries] == ["r-0", "r-1"]
    assert reads.listed == [
        {
            "org": "o",
            "namespace": "n",
            "states": list(OPEN_STATES),
            "kinds": [],
            "target_kind": "",
            "target_key": "",
            "assignee": "",
            "reporter": "",
            "limit": 2,
            "oldest_first": True,
        }
    ]


def test_a_document_report_names_its_address_only_when_the_namespace_still_knows_the_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the address of a mirrored copy, or of a document the namespace no
    longer holds, is served, or when a mirrored copy's address is read at all."""
    own = {"target_kind": "document", "target_copy": ""}
    reads = _Reads(
        monkeypatch,
        [
            _report(0, **own, target_key="wiki:held"),
            _report(1, **own, target_key="wiki:gone"),
            # A mirrored copy at an address the namespace also holds a document at.
            _report(2, target_kind="document", target_key="wiki:held", target_copy="mirror/7"),
            _report(3, target_kind="document", target_key="drive:plan", target_copy="mirror/8"),
        ],
    )
    reads.known = {"wiki:held", "drive:plan"}
    _, _, entries = _read()
    assert [(e.target_kind, e.target_key) for e in entries] == [
        ("document", "wiki:held"),
        ("document", ""),
        ("document", ""),
        ("document", ""),
    ]
    # Only the namespace's own documents are looked up.
    assert reads.checked == [["wiki:held", "wiki:gone"]]
    assert "drive:plan" not in str(entries) and "mirror/" not in str(entries)


def test_a_report_about_a_withheld_copy_names_no_address_and_the_copy_is_not_looked_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the address of an assigned source's copy that nobody verified within
    the bound is served, or when the store is asked for it."""
    withheld = withhold("o", "n")
    # A copy of another source of the namespace, which holds no stamp past the bound.
    verified = assigned_uri("7b1e2c3d-4f5a-4b6c-8d7e-9f0a1b2c3d4e", "doc-2")
    own = {"target_kind": "document", "target_copy": ""}
    reads = _Reads(
        monkeypatch,
        [
            _report(0, **own, target_key="wiki:held"),
            _report(1, **own, target_key=withheld),
            _report(2, **own, target_key=verified),
        ],
    )
    reads.known = {"wiki:held", withheld, verified}
    _, _, entries = _read()
    assert [(e.target_kind, e.target_key) for e in entries] == [
        ("document", "wiki:held"),
        ("document", ""),
        ("document", verified),
    ]
    assert reads.checked == [["wiki:held", verified]]


def test_a_report_with_no_target_is_an_entry_with_no_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _Reads(monkeypatch, [_report(0, kind="missing", target_kind="", target_key="")])
    _, _, (entry,) = _read()
    assert (entry.target_kind, entry.target_key, entry.label) == ("report", "", "missing")
    # No document is named, so none is read.
    assert reads.checked == []


@pytest.mark.parametrize("state", OPEN_STATES)
def test_an_entry_carries_no_words_of_the_report(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Fails when a problem text, a correction, a reporter, an assignee or a reason is
    in the entry."""
    _Reads(monkeypatch, [_report(4, kind="outdated", state=state)])
    _, _, (entry,) = _read()
    assert entry == Entry(
        kind="report",
        target_kind="memory",
        target_key="policy/4",
        agent="-",
        ref="r-4",
        revision=None,
        state=state,
        label="outdated",
        # When the report was filed, not when it last changed.
        waiting_since=FILED + timedelta(hours=4),
    )
    assert not [word for word in WORDS.values() if word in str(entry)]


def _waiting(caller: Caller) -> Any:
    return asyncio.run(
        worklist_app.waiting("o", "n", 30, 10, WHOLE_NAMESPACE, caller=caller, kinds=None)
    )


def _only_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    """The kinds of memory rows, none waiting, and the report kind with its lister."""
    kinds = tuple(k for k in KINDS if k.row or k.kind == "report")
    monkeypatch.setattr(worklist_app, "KINDS", kinds)
    monkeypatch.setattr(worklist_app, "LISTERS", {"report": knowledge_worklist.open_reports})
    RecordingCH(strict=False).install(monkeypatch)


def test_a_count_that_cannot_be_read_makes_the_kind_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the call fails, when an unread table is answered as holding no report,
    or when the other kinds do not answer."""
    reads = _Reads(monkeypatch, [_report(0)])
    reads.count_error = BackendUnavailableError("the store is away")
    _only_reports(monkeypatch)
    with degradations.scoped():
        found = _waiting(ADMIN)
        noted = degradations.current()
    assert [(c.kind.kind, c.total) for c in found.kinds] == [
        ("conflict", 0),
        ("evidence_changed", 0),
        ("stale_verification", 0),
        ("recheck_due", 0),
        ("proposal", 0),
    ]
    assert [(n.kind, n.cause, n.listing_role, n.code) for n in found.not_listed] == [
        ("report", "unavailable", "admin", "BACKEND_UNAVAILABLE")
    ]
    assert (found.entries, reads.listed) == ([], [])
    assert noted == ["namespace.worklist: kind_unavailable (report)"]


@pytest.mark.parametrize("role", ["viewer", "writer"])
def test_a_caller_below_admin_never_reaches_the_report_reads(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """Fails when a report is counted or listed for a caller below admin."""
    reads = _Reads(monkeypatch, [_report(0)])
    _only_reports(monkeypatch)
    found = _waiting(Caller(role, "bob"))
    assert [(n.kind, n.cause, n.listing_role, n.code) for n in found.not_listed] == [
        ("report", "role", "admin", "")
    ]
    assert all(c.kind.kind != "report" for c in found.kinds)
    assert (found.entries, reads.counted, reads.listed) == ([], [], [])
    # An admin is listed it.
    found = _waiting(ADMIN)
    assert [(e.kind, e.ref) for e in found.entries] == [("report", "r-0")]
    assert found.not_listed == []
