"""A rolling upgrade from N-1 to N and back, through the `loom` command and a source
worker, against the answers each step's op serves (`tests/unit/journey_answers.py`).

Rolling the servers is Helm's: the roll enters as the `ops.capabilities` answers of an
N-1 and an N server, and the end of a migration's rollout as the fleet fields of the next
one. A worker runs its turn against each server: the N-1 one is sent `put`, the N one
`put_batch`, and neither, while the roll runs, a document the upstream lists with its
access list. A fleet-gated setting and an index method change are refused until the
fleet reports their migration, the back-fill and the queued builds show their progress,
and a labelled write waits for the label release. Meanwhile ClickHouse moves from the
floor to the next line once `loom upgrade check` finds a fresh backup and a staging soak
of the release, and the Deployment settings answer shows the version before and after.
A person erasure, here of a preview that selects a code-host item, is refused with the
fleet gate's `rollout_incomplete` answer while a server runs an older release; no op
reports the release that gate waits for, so the same request, sent again from the
preview the refusal kept, is how the command learns the rollout ended. The rollback
leaves a one-document Remove refused with nothing removed, and every source syncing.
"""

from __future__ import annotations

import asyncio
import functools
import importlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from loom.capabilities import Capabilities, write_labels_of
from loom.erasure import N1_REMOVE_WORDS

from server.auth import machines
from server.cli import upgrade_check
from server.cli.settings_cmd import warning_lines
from server.core import backup_points, settings_overrides
from server.core.backup_groups import GROUPS, HeadRow, RestorableSet, restorable_set
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.schema import preflight
from server.erasure.app.suppressions import RETURNS
from server.insights.app import setting_gates, setting_notices
from server.knowledge.app import source_worker_budget as budget
from server.operations.capabilities import capability_snapshot
from tests.unit.journey_answers import (
    CALLER,
    ORG,
    Answer,
    Journey,
    journey_answers,
    refused,
    served,
    whoami,
)

if TYPE_CHECKING:
    from loom_source_worker.sync import TurnReport
    from loom_source_worker.sync_binding import SyncBinding
    from loom_source_worker.sync_types import Page, SyncDocument

# The worker package is not installed beside the server's unit tests: the test puts its
# directory on the path, and the steps that run a worker import it from there.
WORKER = Path(__file__).resolve().parents[2] / "source_worker"
OLDER, NEWER = "older.loom.example", "newer.loom.example"
NAMESPACE = "eng"
CAPABILITIES = "ops.capabilities"
SETTING = "audit_reads_required"
# The op N adds: an N-1 server lists it nowhere.
NEW_OP = "knowledge.source.locate"
CLAIM, STORED, PUT, BATCH, COMMIT = (
    f"knowledge.source.worker.{op}" for op in ("claim", "stored", "put", "put_batch", "commit")
)
# What each server's claim tells a worker it serves while the roll runs: N's fixed words,
# without the ones a claim adds once the whole fleet runs N (`access_lists` among them),
# and N-1's, spelled as that release served them: none of the batches N adds.
NEWER_FEATURES = list(budget.WORKER_FEATURES)
OLDER_FEATURES = [
    "budget_reservations",
    "contract_v2",
    "put_dates",
    "contract_declared",
    "link_patterns",
]
# The page every reader of the namespace reads, and the page the upstream shares with its
# owner alone.
HANDBOOK, SALARIES = "handbook", "salaries"
ENTRY = "sx_41a2c9e0b7d1"
LINK = "https://wiki.example.com/pages/offsite-plan"
# The ClickHouse the deployment runs: the floor's own patch, the oldest release Loom
# admits; the release it upgrades to, a patch on the next line; and the line
# `compatibility` pins while the replicas run both.
CH_FLOOR = ".".join(map(str, preflight.MIN_PATCH_BY_LINE[preflight.MIN_VERSION]))
CH_TARGET = f"{preflight.MIN_VERSION[0]}.{preflight.MIN_VERSION[1] + 1}.3.17"
FLOOR_LINE = ".".join(map(str, preflight.MIN_VERSION))
# When `loom upgrade check` runs, and the migration head each group's backup is at.
CHECKED_AT = datetime(2026, 6, 2, 9, 30, tzinfo=UTC)
BACKUP_HEAD = 356
# What the setting's notices say on two self-hosted replicas, both active.
REPLICA_DOWN = setting_notices.REPLICA_DOWN_TEXT.format(
    setting=SETTING, value="bots", active=2, replicas=2
)


# ============================================================
# Answers
# ============================================================


@functools.cache
def _ops(newer: bool) -> list[dict[str, Any]]:
    """The ops a server of N, or of N-1, lists: N-1 none that N adds."""
    ops = capability_snapshot()["ops"]
    return [{"name": n, **ops[n]} for n in sorted(ops) if newer or n != NEW_OP]


def _older() -> Answer:
    """An N-1 server's `ops.capabilities`: no op of N and none of N's fleet fields."""
    return served(
        CAPABILITIES, {"build_commit": "0a1b2c3", "schema_version": "1", "ops": _ops(False)}
    )


def _newer(**fleet: str) -> Answer:
    """An N server's `ops.capabilities`, with each fleet field `fleet` names."""
    answer = {
        "build_commit": "4d5e6f7",
        "schema_version": "1",
        "ops": _ops(True),
        "access_lists": "pending",
        "write_labels": "pending",
        SETTING: "off",
        **fleet,
    }
    return served(CAPABILITIES, answer)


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
        if budget.PUT_BATCH in features
        else served(PUT, {"status": "stored", "source_uri": "wiki:handbook"})
    )
    committed = served(COMMIT, {"status": "ok", "source_id": "src-wiki"})
    before = _stored(held) if held else _stored()
    return [_claim(features), before, upload, committed, _stored(revision), committed]


def _scope(scope: str, configured: str, phase: str) -> dict[str, Any]:
    return {
        "scope": scope,
        "configured": configured,
        "serving": "codes_first",
        "phase": phase,
        "source": "override" if configured != "codes_first" else "default",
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


class _TwoReplicas:
    """ClickHouse as the replica layout read finds it: the receipts table on two
    self-hosted replicas, both active."""

    async def query_all(self, sql: str, params: Any) -> list[dict[str, Any]]:
        return [{"engine": "ReplicatedMergeTree", "total_replicas": 2, "active_replicas": 2}]


def _setting_stored() -> Answer:
    """`admin/settings.set`'s answer to `audit_reads_required=bots` on two self-hosted
    replicas, with the warnings N's `setting_notices.advise` writes for it."""
    before, after = _setting_row("off"), _setting_row("bots")
    warnings = asyncio.run(
        setting_notices.advise(SETTING, before=before, after=after, ch=_TwoReplicas())
    )
    return served("admin/settings.set", {"ok": True, "setting": after, "warnings": warnings})


def _deployment_settings(version: str) -> Answer:
    """The Deployment settings answer while `audit_reads_required` covers bots' reads on
    two self-hosted replicas, with ClickHouse at `version` against Loom's floor."""
    notice = {"code": "receipts_refused_while_replica_down", "setting": SETTING}
    return served(
        "admin/settings.list",
        {
            "settings": [_setting_row("bots")],
            "clickhouse": {
                "version": version,
                "floor": preflight.floor_of(version),
                "admitted": preflight.admitted(version),
            },
            "notices": [{**notice, "text": REPLICA_DOWN}],
        },
    )


def _soak_record(soaked: timedelta) -> str:
    """Staging's soak record as `loom upgrade soak-record` writes it: both replicas, seen
    when the check runs, have run `CH_TARGET` for `soaked`."""
    uptime_s = int(soaked.total_seconds())
    replicas = [
        upgrade_check.ReplicaSeen(replica=replica, version=CH_TARGET, uptime_s=uptime_s)
        for replica in ("3f9a0c2e7b14", "8d21e6f04a9c")
    ]
    seen = upgrade_check.SoakObservation(observed_at=CHECKED_AT, replicas=replicas)
    return upgrade_check.SoakRecord(deployment="staging", observations=[seen]).model_dump_json()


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
    with an access list that names its owner alone."""

    budgeted = False
    absence_retires = True

    def __init__(self, revision: str) -> None:
        self.revision = revision
        self.types = importlib.import_module("loom_source_worker.sync_types")

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        at, listed = "2026-06-01T08:00:00+00:00", self.types.Listed
        items = [
            listed(HANDBOOK, self.revision, at, "Handbook", f"https://wiki.example.com/{HANDBOOK}"),
            listed(SALARIES, "r1", at, "Salaries", f"https://wiki.example.com/{SALARIES}"),
        ]
        yield self.types.Page(items=items, gone=[], checkpoint="1", complete=True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        owner_only = document_id == SALARIES
        access = (
            self.types.SyncAccess(emails=(CALLER,), checked_at="2026-06-01T09:00:00+00:00")
            if owner_only
            else None
        )
        return self.types.SyncDocument(
            id=document_id,
            title=document_id.title(),
            text=f"The {document_id} page.",
            link=f"https://wiki.example.com/{document_id}",
            revision="r1" if owner_only else self.revision,
            modified_at="2026-06-01T08:00:00+00:00",
            access=access,
        )

    async def removed(self, document_id: str, *, deadline: float) -> str:
        return "present"


class _Backend:
    def __init__(self, reader: _Wiki) -> None:
        self.reader = reader

    async def bind(self, binding: SyncBinding) -> _Wiki:
        return self.reader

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
    sync = importlib.import_module("loom_source_worker.sync")
    client = importlib.import_module("loom_source_worker.loom_client")

    async def idle(seconds: float) -> None:
        return None

    async def turn() -> TurnReport:
        loom = client.HttpLoom(
            origin=f"https://{host}",
            org=ORG,
            token=lambda: "worker-token",
            transport=journey.transport,
            sleep=idle,
        )
        try:
            return await sync.run_turn(
                loom,
                _Backend(_Wiki(revision)),
                readers=["mcp_mapped"],
                digests=["d" * 64],
                limits=sync.SyncLimits(),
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


def _capabilities_read(journey: Journey) -> dict[str, Any]:
    return dict(json.loads(journey.loom("call", CAPABILITIES).out))


def _roll_starts(journey: Journey) -> None:
    """N rolls out beside N-1: one server answers as each build, and a client reads N's
    op on the N server alone, and the label release as pending on both."""
    journey.queue(_older(), _newer())
    older, newer = (Capabilities.from_response(_capabilities_read(journey), None) for _ in range(2))
    assert (older.has(NEW_OP), older.write_labels) == (False, "pending")
    assert (newer.has(NEW_OP), newer.write_labels) == (True, "pending")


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


def _fleet_behind(monkeypatch: pytest.MonkeyPatch) -> PreconditionFailedError:
    """N's refusal of `audit_reads_required=bots` at save (`setting_gates.refuse_early`)
    while an N-1 process serves, with no override stored."""

    async def no_overrides(*, ch: Any = None) -> dict[str, Any]:
        return {}

    async def behind(ch: Any, migration: int) -> bool:
        return False

    with monkeypatch.context() as patched, pytest.raises(PreconditionFailedError) as refusal:
        patched.setattr(settings_overrides, "refresh", no_overrides)
        patched.setattr(machines, "fleet_at", behind)
        asyncio.run(setting_gates.refuse_early(SETTING, "bots", clear=False, ch=object()))
    return refusal.value


def _fleet_gated_changes_are_refused(journey: Journey, monkeypatch: pytest.MonkeyPatch) -> None:
    """While an N-1 process serves, a receipt setting older builds ignore and an index
    method change are refused, and nothing is stored."""
    behind = _fleet_behind(monkeypatch)
    journey.queue(
        refused("admin/settings.set", behind),
        _method_set(False),
        refused("knowledge.vector_search_set", machines.rollout_refusal()),
    )
    set_bots = ["call", "/v1/admin/settings.set", f"name={SETTING}", "value=bots"]
    err = journey.loom(*set_bots, exits=1).err
    assert "fleet_not_ready" in err and behind.message in err, err
    printed = journey.loom(
        "knowledge", "vector-search", "set", "ivf", "--namespace", NAMESPACE, "--apply", exits=1
    )
    assert printed.out == "", printed.out
    assert f"HTTP 503 OVERLOADED: {machines.ROLLOUT_INCOMPLETE}" in printed.err, printed.err
    assert [b["dry_run"] for b in journey.bodies("knowledge.vector_search_set")] == [True, False]


def _backfill_and_builds_show_their_progress(journey: Journey) -> None:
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
    out = journey.loom("knowledge", "vector-search", "status", "--namespace", NAMESPACE).out
    assert "Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows)" in out, out
    assert "whole namespace: configured ivf; serving codes_first; clustering" in out, out
    assert "agent:support: configured hnsw; serving codes_first; waiting for a build slot" in out, (
        out
    )


def _fleet_gated_changes_apply_once_the_roll_ends(journey: Journey) -> None:
    """Every process runs N: the fleet answer says so, the setting is stored with the
    warning of its replica layout and the change that takes it back, and the method
    change applies."""
    journey.queue(
        _newer(access_lists="enforced"),
        _setting_stored(),
        _newer(access_lists="enforced", **{SETTING: "bots"}),
        _method_set(False),
        _method_set(True),
    )
    assert _capabilities_read(journey)["access_lists"] == "enforced"
    stored = json.loads(
        journey.loom("call", "/v1/admin/settings.set", f"name={SETTING}", "value=bots").out
    )
    assert stored["setting"]["value"] == "bots"
    assert [line for w in stored["warnings"] for line in warning_lines(w)] == [
        f"! {REPLICA_DOWN}",
        f"Undo: loom settings reset {SETTING}",
    ]
    assert _capabilities_read(journey)[SETTING] == "bots"
    out = journey.loom(
        "knowledge", "vector-search", "set", "ivf", "--namespace", NAMESPACE, "--apply"
    ).out
    assert "Applied: whole namespace: configured ivf; serving codes_first; clustering" in out


def _labelled_writes_are_refused_while_pending(journey: Journey) -> None:
    """`write_labels` reads `pending` while the label release rolls, and a labelled write
    is refused with the fleet gate's refusal."""
    journey.queue(
        _newer(access_lists="enforced", **{SETTING: "bots"}),
        refused("knowledge.upsert", machines.rollout_refusal()),
    )
    assert write_labels_of(_capabilities_read(journey)) == "pending"
    err = journey.loom(
        "call", "knowledge.upsert", f"namespace={NAMESPACE}", "source_uri=notes://release-plan",
        "content=The release plan.", "labels=finance", exits=1,
    ).err  # fmt: skip
    assert "rollout_incomplete" in err, err
    [write] = journey.bodies("knowledge.upsert")
    assert write["labels"] == ["finance"]


def _upgrade_check(
    journey: Journey,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    backed_up: timedelta,
    soaked: timedelta,
    exits: int = 0,
) -> list[str]:
    """The lines `loom upgrade check --target CH_TARGET` prints on two replicas at the
    floor, each group's backup taken `backed_up` before the check, and staging's record
    of `soaked` on the target. The command reads the replicas, the deployment's id and
    its backups from ClickHouse on the host, so those reads are answered here."""
    (tmp_path / "soak.json").write_text(_soak_record(soaked))
    point = CHECKED_AT.replace(tzinfo=None) - backed_up
    backups = restorable_set(
        HeadRow(table_group=g, head=BACKUP_HEAD, newest_completed=point, oldest=point)
        for g in GROUPS
    )

    def connected(run: Callable[[Any], Awaitable[int]], **_: Any) -> int:
        return asyncio.run(run(object()))

    async def replicas(ch: Any) -> list[upgrade_check.Seen]:
        return [upgrade_check.Seen(host, CH_FLOOR, 86_400) for host in ("ch-1", "ch-2")]

    async def production(ch: Any) -> str:
        return "production"

    async def restorable(ch: Any = None) -> RestorableSet:
        return backups

    with monkeypatch.context() as patched:
        patched.setattr(upgrade_check, "run_connected", connected)
        patched.setattr(upgrade_check, "seen_now", replicas)
        patched.setattr(upgrade_check, "deployment_id", production)
        patched.setattr(upgrade_check, "_now", lambda: CHECKED_AT)
        patched.setattr(backup_points, "restorable", restorable)
        check = ["upgrade", "check", "--target", CH_TARGET, "--soak-record", "soak.json"]
        return journey.loom(*check, exits=exits).out.splitlines()


def _deployment_settings_show(journey: Journey, version: str) -> None:
    """Deployment settings shows ClickHouse at `version`, admitted against the floor's
    patch, and names the replica shape that refuses covered reads while one is down."""
    shown = json.loads(journey.loom("call", "/v1/admin/settings.list").out)
    assert shown["clickhouse"] == {"version": version, "floor": CH_FLOOR, "admitted": True}
    [notice] = shown["notices"]
    assert notice["code"] == "receipts_refused_while_replica_down"
    assert "Add a third replica" in notice["text"]


def _clickhouse_upgrades_once_backed_up_and_soaked(
    journey: Journey, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Deployment settings shows ClickHouse at the floor. `loom upgrade check` refuses the
    next line's release while the backups are three days old and staging has run it for
    two days; with an hour-old backup of each group and an eight-day soak every line is
    ok, and the last names the line `compatibility` pins during the roll. Once the
    replicas run the release, Deployment settings shows it."""
    journey.queue(_deployment_settings(CH_FLOOR), _deployment_settings(CH_TARGET))
    _deployment_settings_show(journey, CH_FLOOR)
    backed_up = timedelta(days=3)
    stale = _upgrade_check(
        journey, monkeypatch, tmp_path, backed_up=backed_up, soaked=timedelta(days=2), exits=1
    )
    point = (CHECKED_AT - backed_up).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert [line for line in stale if not line.startswith("ok ")] == [
        "soak period: 7 days",
        *(
            f"FAILED  no restorable backup of {g} in the last 24 hours (restorable set at "
            f"migration head {BACKUP_HEAD}: {point}): run loom backup run --group {g}"
            for g in GROUPS
        ),
        f"FAILED  the soak record shows {CH_TARGET} for 2d, less than the soak period of 7 days",
    ]
    fresh = _upgrade_check(
        journey, monkeypatch, tmp_path, backed_up=timedelta(hours=1), soaked=timedelta(days=8)
    )
    assert [line for line in fresh if not line.startswith("ok ")] == [
        "soak period: 7 days",
        f"during the roll, set compatibility = '{FLOOR_LINE}' in the profile Loom's users "
        f"read; keep it until 24 hours after the last replica runs {CH_TARGET} "
        f"(`loom upgrade window --from {CH_FLOOR}`)",
    ]
    assert [line for line in fresh if " backup: " in line] == [
        f"ok      backup: {g} restorable at migration head {BACKUP_HEAD}, 1h ago" for g in GROUPS
    ]
    assert f"ok      soak: {CH_TARGET} ran on staging for 8d" in fresh
    _deployment_settings_show(journey, CH_TARGET)


def _labelled_writes_are_enforced_once_the_release_rolls(journey: Journey) -> None:
    """Every process runs the label release: `write_labels` reads `enforced`."""
    journey.queue(_newer(access_lists="enforced", write_labels="enforced", **{SETTING: "bots"}))
    assert write_labels_of(_capabilities_read(journey)) == "enforced"


def _person_erasure_waits_for_the_fleet(journey: Journey, tmp_path: Path) -> None:
    """A person erasure whose preview selects a code-host issue is refused with the fleet
    gate's `rollout_incomplete` answer, which every person erasure gets while a server runs
    an older release, and keeps the preview file; sent again unchanged once every server
    runs the release, it starts and deletes the file."""
    started = {
        "erasure_id": "er-91c2",
        "status": "in_progress",
        "steps": [],
        "requested_at": "2026-06-02T10:05:00Z",
    }
    journey.queue(
        served("erasure.speaker_preview", _preview()),
        whoami(CALLER),
        refused("erasure.request", machines.rollout_refusal()),
        whoami(CALLER),
        served("erasure.request", started),
    )
    journey.loom(
        "erasure", "speaker", "preview", "--namespace", NAMESPACE, "--email",
        "ana.ruiz@example.com", "--upstream-id", "github:ana-r", "--save", "p.json",
    )  # fmt: skip
    erase = ["erasure", "speaker", "erase", "--preview-file", "p.json", "--confirm", "erase"]
    err = journey.loom(*erase, exits=1).err
    assert machines.ROLLOUT_INCOMPLETE in err and "rollout_incomplete" in err, err
    assert (tmp_path / "p.json").exists()
    out = journey.loom(*erase).out
    assert "Erasure er-91c2 started. Deleted p.json." in out, out
    assert not (tmp_path / "p.json").exists()
    sent = journey.bodies("erasure.request")
    assert sent[0] == sent[1] and sent[0]["scope_type"] == "speaker"
    scope = json.loads(sent[0]["scope_value"])
    assert (scope["preview_id"], scope["identifiers"]["upstream_ids"]) == (
        "pv-7f3a",
        ["github:ana-r"],
    )


def _rollback_keeps_sources_syncing(journey: Journey) -> None:
    """Back on N-1: a client reads the label release as pending again, the one-document
    Remove is refused with nothing removed, and the worker's next turn and each source's
    row still sync."""
    older_refusal = ValidationError(
        f"{RETURNS} Type the entry id in confirm to remove it.", code="CONFIRM_REQUIRED"
    )
    journey.queue(
        _older(),
        refused("erasure.suppressions_remove", older_refusal),
        *_turn_answers(OLDER_FEATURES, "r2", "r3"),
        _sources(),
    )
    assert write_labels_of(_capabilities_read(journey)) == "pending"
    err = journey.loom(
        "erasure", "suppressions", "remove", ENTRY, "--namespace", NAMESPACE, "--address", LINK,
        "--confirm", LINK, exits=1,
    ).err  # fmt: skip
    assert err.strip() == f"loom erasure: {N1_REMOVE_WORDS}", err
    [remove] = journey.bodies("erasure.suppressions_remove")
    assert (remove["address"], remove["confirm"]) == (LINK, LINK)
    report = _worker_turn(journey, OLDER, "r3")
    assert (report.outcome, report.counts["uploaded"], report.counts["withheld_n1"]) == (
        "done",
        1,
        1,
    )
    out = journey.loom("call", "knowledge.source.list", f"namespace={NAMESPACE}").out
    assert {s["name"]: s["sync"]["status"] for s in json.loads(out)["sources"]} == {
        "wiki": "ok",
        "app-issues": "ok",
    }


def test_a_rolling_upgrade_withholds_permissioned_rows_and_rollback_keeps_sources_syncing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.syspath_prepend(str(WORKER))
    journey = journey_answers(monkeypatch, tmp_path, capsys)

    _roll_starts(journey)
    _workers_sync_through_the_roll(journey)
    _fleet_gated_changes_are_refused(journey, monkeypatch)
    _backfill_and_builds_show_their_progress(journey)
    _fleet_gated_changes_apply_once_the_roll_ends(journey)
    _labelled_writes_are_refused_while_pending(journey)
    _clickhouse_upgrades_once_backed_up_and_soaked(journey, monkeypatch, tmp_path)
    _labelled_writes_are_enforced_once_the_release_rolls(journey)
    _person_erasure_waits_for_the_fleet(journey, tmp_path)
    _rollback_keeps_sources_syncing(journey)

    # Outcome: no upload carried the permissioned page to an N-1 server, nor to any
    # server while one process stored no lists, and every source kept syncing after the
    # rollback.
    uploads = [s for s in journey.sent if s.op in (PUT, BATCH)]
    assert {s.host for s in uploads} == {OLDER, NEWER}
    assert not any(SALARIES in json.dumps(s.body) for s in uploads)
    journey.done()
