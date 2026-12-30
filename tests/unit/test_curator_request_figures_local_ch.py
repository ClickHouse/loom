"""The figures of a request for opinions, as `curator.status` serves them under
`opinions.request`, on clickhouse-local.

`asked`, `answered`, `calls` and `usd` count the proposals the request's filer chose, so
they reach a viewer only when that viewer reads every proposal the request's row names.
The namespace holds a plain proposal, a labelled one in the derived shadow and one that
carries a removal. A viewer who reads every row and an admin whose labels leave out the
proposal with the removal, who filed the request on the other two, are served the
figures, also once those proposals are accepted, rejected or deleted. A viewer whose
labels leave out the labelled proposal is served each figure as 0 with `unavailable`
`unreadable`, the same answer whether that proposal is still held or no row holds it.
Each viewer sends one statement for the check, run as private work that no part of
`Server-Timing` counts, and the viewer whose labels leave out the labelled proposal
sends the same statement, with the same parameters, whether it is held or not."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch, diagnostics, label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.memory.app import curator_status
from server.memory.domain import curator as codes
from server.memory.store import curator as curator_store
from server.tasks.app import run as run_app
from server.tasks.domain.session_runs import PASS_AGENT, request_run_id
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "team"
SHADOW = naming.shadow_of(NS)
# The removal entry of the row a narrowed admin does not hold, and the shadow's label set.
ENTRY = "elsewhere#1:exclude"
LABEL_SET = 7
PLAIN, LABELLED, REMOVED = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
FILED_S = 1_767_000_000

# Reads every row of the namespace and of its shadow.
EVERY = LabelScope(targets=(NS,), shadows={SHADOW: (LABEL_SET,)})
# An admin narrowed by a removal: reads `PLAIN` and `LABELLED`, not `REMOVED`.
FILER = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, shadows={SHADOW: (LABEL_SET,)})
# Reads no label set of the shadow: `PLAIN` and `REMOVED`, not `LABELLED`.
LEFT_OUT = LabelScope(targets=(NS,))

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value, "
    "status, content_sha256, version, reach_removed, label_set_id, tombstoned_at"
)


class _Sent(KeptCH):
    """A KeptCH that keeps each read it answers, with its parameters and whether it ran
    as private work, and the settings `server.core.ch` would send with it."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, str, bool]] = []
        self.settings: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, repr(sorted((params or {}).items())), diagnostics.codes_only()))
        self.settings.append(ch.statement_settings(sql, kw.get("settings")))
        return await super().query_all(sql, params, **kw)


def _viewer(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


def _proposal(
    memory_id: str,
    key: str,
    *,
    namespace: str = NS,
    removed: bool = False,
    status: str = "proposed",
    version: int = 1,
) -> str:
    reach = f"['{ENTRY}']" if removed else "[]"
    label_set = LABEL_SET if namespace == SHADOW else 0
    tombstoned_at = "'2026-01-01 00:00:00'" if status == "tombstoned" else "NULL"
    return (
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', '{memory_id}', 'fact', 'v', "
        f"'{status}', '{'c' * 64}', {version}, {reach}, {label_set}, {tombstoned_at})"
    )


def _closed(named: list[str], **stored: Any) -> dict[str, Any]:
    """What the worker stores when it closes a request on `named`: two opinions, two
    calls and their cost, with the id list the request was filed with."""
    opinion = {"verdict": "fits", "reason": "in_scope", "guide_revision": 3}
    return {
        "asked": len(named),
        "ids": [{"memory_id": i, "hash_prefix": "0" * 16} for i in named],
        "taken_s": FILED_S + 60,
        "outcome": "done",
        "priced": True,
        "prompt_version": 1,
        "model": "unavailable",
        "llm_calls": len(named),
        "spend_usd": 0.01 * len(named),
        "opinions": [{**opinion, "memory_id": i, "hash_prefix": "0" * 16} for i in named],
        "unanswered": [],
        **stored,
    }


async def _world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, Any],
    *,
    held: bool,
    decided: str,
) -> _Sent:
    """The namespace's three proposals and its newest request row, closed with `metadata`.
    With `held` false no row holds `LABELLED`: erased, or a viewer's labels hide it. With
    `decided`, each proposal's newest version, written after the request closed, has that
    status instead of `proposed`."""
    ch = _Sent(tmp_path, ddl("memory"))
    named = [(PLAIN, "k1", NS, False), (REMOVED, "k3", NS, True)]
    if held:
        named.append((LABELLED, "k2", SHADOW, False))
    rows = [_proposal(i, key, namespace=ns, removed=rm) for i, key, ns, rm in named]
    if decided:
        rows += [
            _proposal(i, key, namespace=ns, removed=rm, status=decided, version=2)
            for i, key, ns, rm in named
        ]
    await ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES {', '.join(rows)}")
    row = {
        "org": ORG,
        "namespace": NS,
        "agent": PASS_AGENT,
        "run_id": request_run_id(FILED_S),
        "status": "completed",
        "started_at": datetime.fromtimestamp(FILED_S, UTC).replace(tzinfo=None),
        "duration_ms": 1500,
        "metadata": json.dumps(metadata),
    }

    async def request_rows(org: str, namespaces: list[str], lower: int, each: int) -> list[Any]:
        assert (org, namespaces, lower, each) == (ORG, [NS], 0, 1)
        return [dict(row)]

    monkeypatch.setattr(run_app, "request_rows", request_rows)
    monkeypatch.setattr(curator_store, "_default_client", lambda: ch)
    return ch


async def _request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: LabelScope,
    metadata: dict[str, Any],
    *,
    held: bool = True,
    decided: str = "",
) -> tuple[dict[str, Any], list[tuple[str, str, bool]]]:
    _viewer(monkeypatch, scope)
    where = tmp_path / f"{id(scope)}-{held}-{decided}"
    ch = await _world(where, monkeypatch, metadata, held=held, decided=decided)
    said = await curator_status.newest_request(ORG, NS)
    assert said is not None
    return said.model_dump(), ch.sent


def _figures(said: dict[str, Any]) -> tuple[Any, ...]:
    return (said["asked"], said["answered"], said["calls"], said["usd"])


_SERVED = {
    "request_id": request_run_id(FILED_S),
    "state": "done",
    "filed_at": "2025-12-29T09:20:00.000Z",
    "asked": 2,
    "answered": 2,
    "calls": 2,
    "usd": 0.02,
    "model": "unavailable",
    "model_title": "Three calls in a row failed",
    "unavailable": "",
}
_WITHHELD = {
    **_SERVED,
    "asked": 0,
    "answered": 0,
    "calls": 0,
    "usd": 0.0,
    "model": "",
    "model_title": "",
    "unavailable": codes.UNREADABLE,
}


async def test_a_viewer_whose_labels_leave_out_a_chosen_proposal_reads_no_figure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The narrowed admin filed the request on `PLAIN` and `LABELLED`. Fails when the
    figures reach a viewer whose labels leave out `LABELLED`: `asked` then counts a row
    that viewer cannot read. Fails too when that viewer's answer, or the statement and
    parameters it sends, differ between `LABELLED` held and no row holding it; when the
    viewer of every row or the narrowed admin is not served the figures; or when any of
    the three sends other than one statement, run as private work."""
    metadata = _closed([PLAIN, LABELLED])
    left_out, sent_left_out = await _request(tmp_path, monkeypatch, LEFT_OUT, metadata)
    assert _figures(left_out) == (0, 0, 0, 0.0)
    gone, sent_gone = await _request(tmp_path, monkeypatch, LEFT_OUT, metadata, held=False)
    # A row the viewer's labels hide answers as one no row holds.
    assert left_out == gone == _WITHHELD
    every, sent_every = await _request(tmp_path, monkeypatch, EVERY, metadata)
    filer, sent_filer = await _request(tmp_path, monkeypatch, FILER, metadata)
    assert every == filer == _SERVED
    assert sent_left_out == sent_gone
    # One statement for each viewer, sent as private work: no part of `Server-Timing`
    # counts what it reads.
    for sent in (sent_every, sent_filer, sent_left_out):
        assert [private for _, _, private in sent] == [True]


async def test_a_removal_the_viewer_does_not_hold_withholds_the_figures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request on `PLAIN` and `REMOVED`, which carries a removal the narrowed admin does
    not hold. Fails when the figures reach that admin, who did not file it, or do not
    reach the viewer of every row."""
    metadata = _closed([PLAIN, REMOVED])
    narrowed, _ = await _request(tmp_path, monkeypatch, FILER, metadata)
    assert narrowed == _WITHHELD
    every, _ = await _request(tmp_path, monkeypatch, EVERY, metadata)
    assert every == _SERVED


@pytest.mark.parametrize(
    "metadata",
    [
        # A row closed without its id list.
        {k: v for k, v in _closed([PLAIN]).items() if k != "ids"},
        # A row that names fewer proposals than it asked about.
        {**_closed([PLAIN]), "asked": 2},
        # An id that is no memory id.
        _closed([PLAIN, "not-an-id"]),
    ],
    ids=["no-ids", "fewer-ids", "malformed-id"],
)
async def test_a_row_that_does_not_name_its_proposals_serves_no_viewer_its_figures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any]
) -> None:
    """Fails when a row whose id list cannot tell which proposals its figures count serves
    them to the viewer of every row, or when the check sends a statement for it."""
    said, sent = await _request(tmp_path, monkeypatch, EVERY, metadata)
    assert _figures(said) == (0, 0, 0, 0.0)
    assert said["unavailable"] == codes.UNREADABLE
    assert sent == []


@pytest.mark.parametrize("decided", ["active", "rejected", "tombstoned"])
async def test_a_proposal_decided_after_the_request_keeps_its_figures_for_a_full_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decided: str
) -> None:
    """Each proposal is accepted, rejected or deleted after the request closed: its newest
    version has that status. Fails when the viewer whose labels leave out `LABELLED` is
    served the figures then, or when the viewer of every row or the narrowed admin who
    filed the request is not."""
    metadata = _closed([PLAIN, LABELLED])
    left_out, _ = await _request(tmp_path, monkeypatch, LEFT_OUT, metadata, decided=decided)
    assert _figures(left_out) == (0, 0, 0, 0.0)
    assert left_out == _WITHHELD
    every, _ = await _request(tmp_path, monkeypatch, EVERY, metadata, decided=decided)
    filer, _ = await _request(tmp_path, monkeypatch, FILER, metadata, decided=decided)
    assert every == filer == _SERVED


async def test_the_check_names_the_status_in_the_query_log_and_no_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check's statement, with the settings `server.core.ch` sends, carries
    the request id in its `log_comment` or its `query_id`: the compute meter joins either
    to the request's ledger row, which would then count a read that follows rows the
    caller cannot read. Fails too when its `log_comment` does not name `curator.status`,
    by which an operator finds it in `system.query_log`."""
    _viewer(monkeypatch, LEFT_OUT)
    sent = await _world(tmp_path, monkeypatch, _closed([PLAIN, LABELLED]), held=True, decided="")
    request_work.begin()
    try:
        with ch.query_tag("curator.status req-123"):
            said = await curator_status.newest_request(ORG, NS)
            # The request's own statements carry its id, in both.
            assert ch.query_settings()["log_comment"] == "curator.status req-123"
            assert ch.statement_settings("SELECT 1")["query_id"].startswith("req-123:")
    finally:
        request_work._current.set(None)
    assert said is not None and said.unavailable == codes.UNREADABLE
    assert [s["log_comment"] for s in sent.settings] == ["curator.status"]
    assert not any("req-123" in str(s.get("query_id") or "") for s in sent.settings)
