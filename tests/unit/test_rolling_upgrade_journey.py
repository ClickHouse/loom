"""A rolling upgrade from N-1 to N and back, through the `loom` command and a source
worker, against the answers each step's op serves (`tests/unit/journey_answers.py`).

Rolling the servers is Helm's: the roll enters as the `ops.capabilities` answers of an
N-1 and an N server, and the end of a migration's rollout as the fleet fields of the next
one. A worker runs its turn against each server: the N-1 one is sent `put`, the N one
`put_batch`, and neither, while the roll runs, a document the upstream lists with its
access list. A fleet-gated setting and an index method change are refused until the
fleet reports their migration, the back-fill and the queued builds show their progress,
a labelled write waits for the label release beside the Deployment settings answer, and
a person erasure that selects a code-host item waits for the release that keeps its
items out. The rollback leaves a one-document Remove refused with nothing removed, and
every source syncing.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from loom.erasure import N1_REMOVE_WORDS
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import Listed, Page, SourceReader, SyncAccess, SyncDocument

from server.auth import machines
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.schema import preflight
from server.erasure.app.suppressions import RETURNS
from server.insights.app import setting_notices
from server.operations.capabilities import capability_snapshot
from tests.unit.journey_answers import Answer, Journey, journey_answers, refused, served

OLDER, NEWER = "older.loom.example", "newer.loom.example"
ORG, NAMESPACE = "acme", "eng"
CAPABILITIES = "ops.capabilities"
SETTING = "audit_reads_required"
# The op N adds: an N-1 server lists it nowhere.
NEW_OP = "knowledge.source.locate"
CLAIM, STORED, PUT, BATCH, COMMIT = (
    f"knowledge.source.worker.{op}" for op in ("claim", "stored", "put", "put_batch", "commit")
)
# What each server tells a worker it serves: N adds batches.
OLDER_FEATURES = ["contract_v2", "put_dates", "contract_declared"]
NEWER_FEATURES = [*OLDER_FEATURES, "link_patterns", "put_batch", "api_version_hold"]
# The page every reader of the namespace reads, and the page the upstream shares with its
# owner alone.
HANDBOOK, SALARIES = "handbook", "salaries"
OWNER_ONLY = SyncAccess(emails=("ana@example.com",), checked_at="2026-06-01T09:00:00+00:00")
ENTRY = "sx_41a2c9e0b7d1"
LINK = "https://wiki.example.com/pages/offsite-plan"
CH_BEFORE, CH_AFTER = "26.8.66.20", "26.9.3.17"


# ============================================================
# Answers
# ============================================================


def _capabilities(build: str, *, newer: bool, **fleet: str | None) -> dict[str, Any]:
    """An `ops.capabilities` answer of the build `build`: an N-1 one lists no op of N and
    none of N's fleet fields, an N one each field `fleet` names."""
    ops = capability_snapshot()["ops"]
    names = sorted(n for n in ops if newer or n != NEW_OP)
    answer: dict[str, Any] = {
        "build_commit": build,
        "schema_version": "1",
        "ops": [{"name": n, **ops[n]} for n in names],
    }
    if newer:
        answer |= {"access_lists": "pending", "write_labels": "pending", SETTING: "off", **fleet}
    return answer


def _older() -> Answer:
    return served(CAPABILITIES, _capabilities("0a1b2c3", newer=False))


def _newer(**fleet: str | None) -> Answer:
    return served(CAPABILITIES, _capabilities("4d5e6f7", newer=True, **fleet))


def _claim(features: list[str]) -> Answer:
    return served(
        CLAIM,
        {
            "status": "claimed",
            "claim": "turn-proof",
            "turn_ends_in_s": 600,
            "server_features": features,
            "source": {
                "namespace": NAMESPACE,
                "name": "wiki",
                "source_id": "src-wiki",
                "reader": "mcp_mapped",
                "ref": "wiki-1",
                "generation": 1,
                "profile_digest": "d" * 64,
                "selection": "listed",
                "changed_since": False,
                "items": [{"id": "*"}],
                "full": True,
            },
        },
    )


def _stored(*revisions: str) -> Answer:
    """The `stored` page that holds the handbook at each of `revisions`."""
    items = [
        {"document_id": HANDBOOK, "revision": r, "content_sha256": "c" * 64, "searchable": True}
        for r in revisions
    ]
    return served(STORED, {"items": items})


def _turn_answers(features: list[str], held: str, revision: str) -> list[Answer]:
    """What a server answers a turn that uploads the handbook at `revision` over its copy
    at `held` ('' for none): the claim, the copies held before and after, the upload and
    both commits."""
    upload = (
        served(BATCH, {"results": [{"status": "stored", "source_uri": "wiki:handbook"}]})
        if "put_batch" in features
        else served(PUT, {"status": "stored", "source_uri": "wiki:handbook"})
    )
    committed = served(COMMIT, {"status": "ok", "source_id": "src-wiki"})
    before = _stored(held) if held else _stored()
    return [_claim(features), before, upload, committed, _stored(revision), committed]


def _scope(scope: str, configured: str, phase: str, **figures: Any) -> dict[str, Any]:
    return {
        "scope": scope,
        "configured": configured,
        "serving": "codes_first",
        "phase": phase,
        "source": "override" if configured != "codes_first" else "default",
        **figures,
    }


def _vector_class(cls: str, *scopes: dict[str, Any], **block: Any) -> dict[str, Any]:
    return {
        "vector_class": cls,
        "default": "codes_first",
        "embedding_model": "text-embedding-3-large",
        "embedding_dim": 3072,
        "scopes": list(scopes),
        **block,
    }


def _dry_run(method: str) -> dict[str, Any]:
    return {
        "method": method,
        "partitions": 4,
        "parts": 12,
        "table_parts": 40,
        "part_budget": 3000,
        "memory_bytes": 0,
        "storage_bytes": 52_428_800,
        "build_seconds": 180,
        "rebuild_seconds": 120,
        "cold_load_seconds": 0,
        "clusters": 240,
    }


def _method_set(applied: bool) -> Answer:
    phase = "clustering" if applied else "ready"
    scope = _scope("", "ivf" if applied else "codes_first", phase)
    return served(
        "knowledge.vector_search_set",
        {
            "classes": [_vector_class("documents", scope)],
            "dry_run": _dry_run("ivf"),
            "changed": applied,
        },
    )


def _setting_row(value: str) -> dict[str, Any]:
    return {
        "name": SETTING,
        "env": "LOOM_AUDIT_READS_REQUIRED",
        "value": value,
        "default": "off",
        "source": "override" if value != "off" else "default",
        "live": True,
        "description": "Which reads commit their read receipts before the reply.",
    }


def _deployment_settings(version: str) -> Answer:
    """The Deployment settings answer while `audit_reads_required` covers bots' reads on
    two self-hosted replicas, with ClickHouse at `version` against Loom's floor."""
    shape = setting_notices.REPLICA_DOWN_TEXT.format(
        setting=SETTING, value="bots", active=2, replicas=2
    )
    return Answer(
        "admin/settings.list",
        200,
        {
            "settings": [_setting_row("bots")],
            "clickhouse": {
                "version": version,
                "floor": preflight.floor_of(version),
                "admitted": preflight.admitted(version),
            },
            "notices": [
                {"code": "receipts_refused_while_replica_down", "setting": SETTING, "text": shape}
            ],
        },
    )


def _preview() -> dict[str, Any]:
    """A preview of the person's words that lists one issue of the code-host source."""
    return {
        "namespaces": [
            {
                "namespace": NAMESPACE,
                "documents": [
                    {
                        "source_uri": "github://acme/app/issues/42",
                        "title": "Export fails on large sheets",
                        "item_type": "issue_thread",
                        "source_name": "app-issues",
                        "revision": 3,
                        "matched_names": ["Ana Ruiz"],
                        "selected_names": ["Ana Ruiz"],
                        "match_basis": "uid",
                        "turns": 2,
                        "turn_sha256s": ["a" * 64, "b" * 64],
                        "role": "commented",
                    }
                ],
                "unchecked": [],
                "resolved": [],
                "name_suggestions": [],
                "titles_naming": [],
                "held": [],
                "decisions_quoting": [],
                "decisions_naming": [],
                "mentions": 0,
                "changes": [],
                "matched_ids": [
                    {"kind": "github", "id": "ana-r", "id_sha256": "e" * 64, "step": "supplied"}
                ],
            }
        ],
        "preview_id": "pv-7f3a",
        "preview_sha256": "f" * 64,
        "leads_with_unchecked": False,
        "as_of": "2026-06-02T10:00:00Z",
    }


def _sources() -> Answer:
    """The namespace's sources after the rollback, each with a turn that ended well."""
    rows = [
        {"name": name, "kind": kind, "sync": {"status": "ok", "health": "current"}}
        for name, kind in (("wiki", "worker"), ("app-issues", "github"))
    ]
    return served("knowledge.source.list", {"sources": rows})


# ============================================================
# The source worker
# ============================================================


class _Wiki:
    """The upstream of the source `wiki`: the handbook at `revision`, and a page it lists
    with its access list."""

    budgeted = False
    absence_retires = True

    def __init__(self, revision: str) -> None:
        self.revision = revision

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        at = "2026-06-01T08:00:00+00:00"
        items = [
            Listed(HANDBOOK, self.revision, at, "Handbook", f"https://wiki.example.com/{HANDBOOK}"),
            Listed(SALARIES, "r1", at, "Salaries", f"https://wiki.example.com/{SALARIES}"),
        ]
        yield Page(items=items, gone=[], checkpoint="1", complete=True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        owner_only = document_id == SALARIES
        return SyncDocument(
            id=document_id,
            title=document_id.title(),
            text=f"The {document_id} page.",
            link=f"https://wiki.example.com/{document_id}",
            revision="r1" if owner_only else self.revision,
            modified_at="2026-06-01T08:00:00+00:00",
            access=OWNER_ONLY if owner_only else None,
        )

    async def removed(self, document_id: str, *, deadline: float) -> str:
        return "present"


class _Backend:
    def __init__(self, reader: _Wiki) -> None:
        self.reader = reader

    async def bind(self, binding: SyncBinding) -> SourceReader:
        return self.reader  # type: ignore[return-value]

    async def still_bound(self, binding: SyncBinding) -> bool:
        return True

    def qualification_plan(self, binding: SyncBinding) -> None:
        return None

    def declared_contract(self, binding: SyncBinding) -> None:
        return None

    def link_pattern(self, binding: SyncBinding) -> str:
        return ""


def _worker_turn(journey: Journey, host: str, revision: str) -> TurnReport:
    """One turn of the worker against the server at `host`."""

    async def idle(seconds: float) -> None:
        return None

    async def turn() -> TurnReport:
        loom = HttpLoom(
            origin=f"https://{host}",
            org=ORG,
            token=lambda: "worker-token",
            transport=journey.transport,
            sleep=idle,
        )
        try:
            return await run_turn(
                loom,
                _Backend(_Wiki(revision)),
                readers=["mcp_mapped"],
                digests=["d" * 64],
                limits=SyncLimits(),
                now=lambda: 0.0,
                sleep=idle,
                wall=lambda: 1780300800.0,
            )
        finally:
            await loom.aclose()

    return asyncio.run(turn())


# ============================================================
# Steps
# ============================================================


def _loom(journey: Journey, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = journey.loom(*argv)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _capabilities_read(journey: Journey, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    code, out, err = _loom(journey, capsys, "call", CAPABILITIES)
    assert code == 0, err
    return dict(json.loads(out))


def _roll_starts(journey: Journey, capsys: pytest.CaptureFixture[str]) -> None:
    """N rolls out beside N-1: one server answers as each build."""
    journey.queue(_older(), _newer())
    older, newer = (_capabilities_read(journey, capsys) for _ in range(2))
    assert NEW_OP not in {op["name"] for op in older["ops"]}
    assert "write_labels" not in older and SETTING not in older
    assert NEW_OP in {op["name"] for op in newer["ops"]}
    assert (newer["access_lists"], newer["write_labels"], newer[SETTING]) == (
        "pending",
        "pending",
        "off",
    )


def _workers_sync_through_the_roll(journey: Journey) -> None:
    """The worker sends the N-1 server `put` and the N server `put_batch`, and neither
    the page it fetched with an access list: no server stores lists until every process
    does."""
    journey.queue(
        *_turn_answers(OLDER_FEATURES, "", "r1"), *_turn_answers(NEWER_FEATURES, "r1", "r2")
    )
    for host, revision in ((OLDER, "r1"), (NEWER, "r2")):
        report = _worker_turn(journey, host, revision)
        assert (report.outcome, report.listing) == ("done", "complete")
        assert report.counts["uploaded"] == report.counts["withheld_n1"] == 1
    assert [p["document_id"] for p in journey.bodies(PUT, OLDER)] == [HANDBOOK]
    assert journey.bodies(BATCH, OLDER) == journey.bodies(PUT, NEWER) == []
    [batch] = journey.bodies(BATCH, NEWER)
    assert [(e["document_id"], e["revision"]) for e in batch["entries"]] == [(HANDBOOK, "r2")]
    for host in (OLDER, NEWER):
        assert journey.bodies(COMMIT, host)[-1]["counts"]["withheld_n1"] == 1


def _fleet_gated_changes_are_refused(journey: Journey, capsys: pytest.CaptureFixture[str]) -> None:
    """While an N-1 process serves, a receipt setting older builds ignore and an index
    method change are refused, and nothing is stored."""
    behind = PreconditionFailedError(
        f"{SETTING}=bots needs every live process on the release that applies it; an older "
        f"one is still serving. Set {SETTING} once the rollout ends.",
        reason="fleet_not_ready",
        setting=SETTING,
    )
    journey.queue(
        refused("admin/settings.set", behind),
        _method_set(False),
        refused("knowledge.vector_search_set", machines.rollout_refusal()),
    )
    code, _, err = _loom(
        journey, capsys, "call", "/v1/admin/settings.set", f"name={SETTING}", "value=bots"
    )
    assert code != 0 and "fleet_not_ready" in err, err
    code, out, err = _loom(
        journey, capsys, "knowledge", "vector-search", "set", "ivf", "--namespace", NAMESPACE,
        "--apply",
    )  # fmt: skip
    assert code == 1 and out == "", out
    assert f"HTTP 503 OVERLOADED: {machines.ROLLOUT_INCOMPLETE}" in err, err
    assert [b["dry_run"] for b in journey.bodies("knowledge.vector_search_set")] == [True, False]


def _backfill_and_builds_show_their_progress(
    journey: Journey, capsys: pytest.CaptureFixture[str]
) -> None:
    """The vector copy's back-fill, a scope's clusters and a queued graph build, as an
    N-1 server answers the status during the roll."""
    copy = {"state": "backfilling", "copied": 1_234_567, "total": 2_939_445, "progress": 42}
    journey.queue(
        served(
            "knowledge.vector_search_status",
            {
                "classes": [
                    _vector_class("documents", _scope("", "ivf", "clustering"), vector_copy=copy),
                    _vector_class("conversations", _scope("agent:support", "hnsw", "queued")),
                ],
                "org_budget": {"memory_share": 0.31},
            },
        )
    )
    code, out, err = _loom(
        journey, capsys, "knowledge", "vector-search", "status", "--namespace", NAMESPACE
    )
    assert code == 0, err
    assert "Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows)" in out, out
    assert "whole namespace: configured ivf; serving codes_first; clustering" in out, out
    assert "agent:support: configured hnsw; serving codes_first; queued" in out, out


def _fleet_gated_changes_apply_once_the_roll_ends(
    journey: Journey, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every process runs N: the fleet answer says so, the setting is stored and the
    method change applies."""
    stored = {"ok": True, "setting": _setting_row("bots"), "warnings": []}
    journey.queue(
        _newer(access_lists="enforced"),
        Answer("admin/settings.set", 200, stored),
        _newer(access_lists="enforced", **{SETTING: "bots"}),
        _method_set(False),
        _method_set(True),
    )
    assert _capabilities_read(journey, capsys)["access_lists"] == "enforced"
    code, out, err = _loom(
        journey, capsys, "call", "/v1/admin/settings.set", f"name={SETTING}", "value=bots"
    )
    assert code == 0, err
    assert json.loads(out)["setting"]["value"] == "bots"
    assert _capabilities_read(journey, capsys)[SETTING] == "bots"
    code, out, err = _loom(
        journey, capsys, "knowledge", "vector-search", "set", "ivf", "--namespace", NAMESPACE,
        "--apply",
    )  # fmt: skip
    assert code == 0, err
    assert "Applied: whole namespace: configured ivf; serving codes_first; clustering" in out


def _labelled_writes_wait_for_the_label_release(
    journey: Journey, capsys: pytest.CaptureFixture[str]
) -> None:
    """`write_labels` reads `pending` while the label release rolls, and a labelled write
    is refused with the fleet gate's refusal; Deployment settings names the replica shape
    that refuses covered reads while one replica is down, and ClickHouse's version against
    the floor before and after its upgrade; then `write_labels` reads `enforced`."""
    rolled = {"access_lists": "enforced", SETTING: "bots"}
    journey.queue(
        _newer(**rolled),
        refused("knowledge.upsert", machines.rollout_refusal()),
        _deployment_settings(CH_BEFORE),
        _deployment_settings(CH_AFTER),
        _newer(**rolled, write_labels="enforced"),
    )
    assert _capabilities_read(journey, capsys)["write_labels"] == "pending"
    code, _, err = _loom(
        journey, capsys, "call", "knowledge.upsert", f"namespace={NAMESPACE}",
        "source_uri=notes://release-plan", "content=The release plan.", "labels=finance",
    )  # fmt: skip
    assert code != 0 and "rollout_incomplete" in err, err
    [write] = journey.bodies("knowledge.upsert")
    assert write["labels"] == ["finance"]
    for version in (CH_BEFORE, CH_AFTER):
        code, out, err = _loom(journey, capsys, "call", "/v1/admin/settings.list")
        assert code == 0, err
        shown = json.loads(out)
        assert shown["clickhouse"] == {
            "version": version,
            "floor": preflight.floor_of(version),
            "admitted": True,
        }
        [notice] = shown["notices"]
        assert notice["code"] == "receipts_refused_while_replica_down"
        assert "Add a third replica" in notice["text"]
    assert _capabilities_read(journey, capsys)["write_labels"] == "enforced"


def _code_host_erasure_waits_for_its_release(
    journey: Journey, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A person erasure whose preview selects a code-host issue is refused, naming the
    upgrade it waits for, until every server keeps such items out; then it starts."""
    started = {
        "erasure_id": "er-91c2",
        "status": "in_progress",
        "steps": [],
        "requested_at": "2026-06-02T10:05:00Z",
    }
    whoami = Answer("whoami", 200, {"authenticated": True, "subject": "ana@example.com"})
    journey.queue(
        served("erasure.speaker_preview", _preview()),
        whoami,
        refused("erasure.request", machines.rollout_refusal()),
        whoami,
        served("erasure.request", started),
    )
    saved = str(tmp_path / "p.json")
    code, out, err = _loom(
        journey, capsys, "erasure", "speaker", "preview", "--namespace", NAMESPACE,
        "--email", "ana.ruiz@example.com", "--upstream-id", "github:ana-r", "--save", saved,
    )  # fmt: skip
    assert code == 0, err
    erase = ["erasure", "speaker", "erase", "--preview-file", saved, "--keep-preview"]
    code, _, err = _loom(journey, capsys, *erase, "--confirm", "erase")
    assert code == 1, err
    assert machines.ROLLOUT_INCOMPLETE in err and "rollout_incomplete" in err, err
    code, out, err = _loom(journey, capsys, *erase, "--confirm", "erase")
    assert code == 0, err
    assert "Erasure er-91c2 started." in out, out
    sent = journey.bodies("erasure.request")
    assert sent[0] == sent[1] and sent[0]["scope_type"] == "speaker"
    scope = json.loads(sent[0]["scope_value"])
    assert (scope["preview_id"], scope["identifiers"]["upstream_ids"]) == (
        "pv-7f3a",
        ["github:ana-r"],
    )


def _rollback_keeps_sources_syncing(journey: Journey, capsys: pytest.CaptureFixture[str]) -> None:
    """Back on N-1: the one-document Remove is refused with nothing removed, and the
    worker's next turn and each source's row still sync."""
    older_refusal = ValidationError(
        f"{RETURNS} Type the entry id in confirm to remove it.", code="CONFIRM_REQUIRED"
    )
    journey.queue(
        _older(),
        refused("erasure.suppressions_remove", older_refusal),
        *_turn_answers(OLDER_FEATURES, "r2", "r3"),
        _sources(),
    )
    assert "write_labels" not in _capabilities_read(journey, capsys)
    code, out, err = _loom(
        journey, capsys, "erasure", "suppressions", "remove", ENTRY, "--namespace", NAMESPACE,
        "--address", LINK, "--confirm", LINK,
    )  # fmt: skip
    assert code == 1 and err.strip() == f"loom erasure: {N1_REMOVE_WORDS}", err
    [remove] = journey.bodies("erasure.suppressions_remove")
    assert (remove["address"], remove["confirm"]) == (LINK, LINK)
    report = _worker_turn(journey, OLDER, "r3")
    assert (report.outcome, report.counts["uploaded"], report.counts["withheld_n1"]) == (
        "done",
        1,
        1,
    )
    code, out, err = _loom(
        journey, capsys, "call", "knowledge.source.list", f"namespace={NAMESPACE}"
    )
    assert code == 0, err
    assert {s["name"]: s["sync"]["status"] for s in json.loads(out)["sources"]} == {
        "wiki": "ok",
        "app-issues": "ok",
    }


def test_a_rolling_upgrade_withholds_permissioned_rows_and_rollback_keeps_sources_syncing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    journey = journey_answers(monkeypatch, tmp_path, {})

    _roll_starts(journey, capsys)
    _workers_sync_through_the_roll(journey)
    _fleet_gated_changes_are_refused(journey, capsys)
    _backfill_and_builds_show_their_progress(journey, capsys)
    _fleet_gated_changes_apply_once_the_roll_ends(journey, capsys)
    _labelled_writes_wait_for_the_label_release(journey, capsys)
    _code_host_erasure_waits_for_its_release(journey, capsys, tmp_path)
    _rollback_keeps_sources_syncing(journey, capsys)

    # Outcome: no upload carried the permissioned page to an N-1 server, nor to any
    # server while one process stored no lists, and every source kept syncing after the
    # rollback.
    uploads = [s for s in journey.sent if s.op in (PUT, BATCH)]
    assert {s.host for s in uploads} == {OLDER, NEWER}
    assert not any(SALARIES in json.dumps(s.body) for s in uploads)
    journey.done()
