"""`compliance.export`'s plan: the window (clamped to now, at most
`compliance_export_max_window_days`), each file's size estimate against
`compliance_export_max_bytes`, and the refusals the plan and the stream route share."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from server.core import audit_keys
from server.core.errors import (
    BackendUnavailableError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.insights.api.models_compliance import (
    PACK_PATH,
    ComplianceExportInput,
    CompliancePackBody,
)
from server.insights.app import audit_signing
from server.insights.app import compliance as pack
from server.insights.domain.compliance import (
    COMPLIANCE_EXPORTS_MIGRATION,
    SCOPE_STATEMENT,
    SECTIONS,
    check_window,
)
from tests.unit import clickhouse_local
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit.clickhouse_local import ddl
from tests.unit.principals import acting_as, principal

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
SINCE = datetime(2026, 1, 1, tzinfo=UTC)


def test_the_fleet_gate_names_the_migration_that_creates_the_table() -> None:
    """Fails when a renumbered migration leaves the gate waiting on another file."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.compliance_exports\b")
    files = [f.name for f in sorted(migrations.glob("*.sql")) if creates.search(f.read_text())]
    assert files == [f"{COMPLIANCE_EXPORTS_MIGRATION:03d}_compliance_exports.sql"]


def test_a_window_of_the_limit_passes_and_one_day_more_names_both_sizes() -> None:
    until = SINCE + timedelta(days=366)
    window = check_window(SINCE, until, now=NOW + timedelta(days=400), max_days=366)
    assert (window.since, window.until) == (SINCE, until)
    with pytest.raises(ValidationError) as wide:
        check_window(SINCE, until + timedelta(days=1), now=NOW + timedelta(days=400), max_days=366)
    assert wide.value.to_detail()["reason"] == "window_too_wide"
    assert (wide.value.to_detail()["days"], wide.value.to_detail()["max_days"]) == (367, 366)
    assert "367 days" in wide.value.message and "366 days" in wide.value.message
    with pytest.raises(ValidationError) as second:
        check_window(
            SINCE, until + timedelta(seconds=1), now=NOW + timedelta(days=400), max_days=366
        )
    assert second.value.to_detail()["days"] == 367


def test_until_is_clamped_to_now_and_cut_to_the_millisecond() -> None:
    now = NOW.replace(microsecond=123456)
    window = check_window(SINCE, NOW + timedelta(days=30), now=now, max_days=366)
    assert window.until == NOW.replace(microsecond=123000)
    late = SINCE.replace(microsecond=999999)
    assert check_window(late, NOW, now=NOW, max_days=366).since == SINCE.replace(microsecond=999000)


@pytest.mark.parametrize(
    ("since", "until"),
    [
        (SINCE, SINCE),
        (SINCE, SINCE - timedelta(days=1)),
        (NOW + timedelta(days=1), NOW + timedelta(days=2)),
    ],
    ids=["empty", "backwards", "in the future"],
)
def test_an_empty_window_is_refused(since: datetime, until: datetime) -> None:
    with pytest.raises(ValidationError) as refused:
        check_window(since, until, now=NOW, max_days=366)
    assert refused.value.to_detail()["reason"] == "window_invalid"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
async def test_the_audit_estimate_depends_on_no_labelled_row(tmp_path: Path) -> None:
    """The audit file's estimate counts only the rows whose subject carries no labels, each
    of which every reader of its namespace is served, so labelled rows the caller may not be
    served, however many or large, move it by nothing, nor do the rows of reviews of
    per-item decisions stored with no item entry, which no caller is served. An estimate
    that counted them would tell an org admin who polls it how many such rows a window
    holds and how large they are."""
    import json

    from server.insights.domain.compliance import Window
    from server.insights.store.compliance import audit_estimate

    ch = clickhouse_local.KeptCH(tmp_path, ddl("audit_log"))
    day = datetime(2026, 3, 2)
    window = Window(day.replace(tzinfo=UTC), (day + timedelta(days=1)).replace(tzinfo=UTC))

    def row(minute: int, subject: dict) -> dict:
        return {
            "ts": (day + timedelta(minutes=minute)).isoformat(sep=" "),
            "event_type": "memory.set",
            "org": "acme",
            "namespace": "team",
            "actor": "sa:writer",
            "subject": json.dumps(subject, sort_keys=True),
            "request_id": f"r{minute}",
        }

    await ch.insert("loom.audit_log", [row(m, {"memory_key": f"k{m}"}) for m in (1, 5, 9)])
    plain = await audit_estimate("acme", "", {}, window, row_bytes=235, ch=ch)
    assert plain == 3 * (235 + len(json.dumps({"memory_key": "k1"}, sort_keys=True)))
    label = {"namespace": "team~derived", "input_namespaces": ["r1#0"], "label_set_id": 7}
    labelled = {"memory_key": "hidden", "pad": "x" * 900, "row_labels": [label]}
    await ch.insert("loom.audit_log", [row(m, labelled) for m in (2, 3, 7)])
    assert await audit_estimate("acme", "", {}, window, row_bytes=235, ch=ch) == plain
    # The review of a per-item decision stored with no item entry: served to nobody.
    reviewed = {"memory_id": "m1", "review_rule": "participant", "pad": "x" * 900}
    await ch.insert("loom.audit_log", [row(m, reviewed) for m in (4, 6)])
    assert await audit_estimate("acme", "", {}, window, row_bytes=235, ch=ch) == plain


def _cut_subjects(removed: int, source: str) -> dict[str, dict]:
    """A subject of each event whose counts or source name a caller with a principal is
    served without: an erasure that removed `removed` rows, one that failed on as many
    left, a copy rule run that matched as many memories of `source`, and a legal hold's
    release that let as many records run."""
    return {
        "erasure.completed": {
            "erasure_id": "e1",
            "scope_type": "namespace",
            "census": {"loom.memory": removed},
            "steps": [{"step": "memory.delete", "rows_affected": removed}],
            "residue_count": 0,
        },
        "erasure.failed": {
            "erasure_id": "e2",
            "error": f"verify.residue: ErasureResidueError: loom.memory={removed}",
        },
        "memory.copy_rule.run": {
            "rule_id": "r1",
            "from_namespace": source,
            "applied": 1,
            "matched": removed,
            "reasons": {"duplicate": removed},
        },
        "knowledge.legal_hold.release": {
            "hold_id": "H-7",
            "released": True,
            "would_run": {"documents": removed, "erasures": removed},
            "dry_run": False,
        },
    }


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
async def test_the_audit_estimate_depends_on_no_subject_a_caller_is_served_cut(
    tmp_path: Path,
) -> None:
    """A row whose subject `audit.list` may serve cut (an erasure's counts, a residue
    failure's, a copy rule run's source name and counts, a legal hold op's counts) counts
    in the audit file's estimate as a row and adds none of its stored length: two orgs
    whose rows a caller with a principal is served alike estimate alike, however many rows
    an erasure removed and however long a source's name. An estimate that summed the
    stored subjects would tell the caller what its answers withhold."""
    import json

    from server.erasure.domain.failure_reason import caller_audit_subject
    from server.insights.domain.compliance import Window
    from server.insights.store.compliance import audit_estimate

    ch = clickhouse_local.KeptCH(tmp_path, ddl("audit_log"))
    day = datetime(2026, 3, 2)
    window = Window(day.replace(tzinfo=UTC), (day + timedelta(days=1)).replace(tzinfo=UTC))
    plain = json.dumps({"memory_key": "k1"}, sort_keys=True)
    worlds = {
        "acme": _cut_subjects(1, "src"),
        "bolt": _cut_subjects(123_456_789_012, "a-source-namespace-the-caller-does-not-read"),
    }

    def served(org: str, event: str, subject: str) -> str:
        return caller_audit_subject(event, subject, org=org, readable_names=frozenset({"team"}))

    for org, subjects in worlds.items():
        rows = [(m, "memory.set", plain) for m in (1, 5, 9)] + [
            (m, event, json.dumps(s, sort_keys=True))
            for m, (event, s) in zip((2, 3, 7, 8), subjects.items(), strict=True)
        ]
        await ch.insert(
            "loom.audit_log",
            [
                {
                    "ts": (day + timedelta(minutes=m)).isoformat(sep=" "),
                    "event_type": event,
                    "org": org,
                    "namespace": "team",
                    "actor": "sa:writer",
                    "subject": subject,
                    "request_id": f"r{m}",
                }
                for m, event, subject in rows
            ],
        )
    # The two orgs' rows answer the caller alike.
    for event in worlds["acme"]:
        acme, bolt = (json.dumps(worlds[o][event], sort_keys=True) for o in ("acme", "bolt"))
        assert served("acme", event, acme) == served("bolt", event, bolt)

    acme = await audit_estimate("acme", "", {}, window, row_bytes=235, ch=ch)
    assert await audit_estimate("bolt", "", {}, window, row_bytes=235, ch=ch) == acme
    # Every row counts, each at the mean of the subjects served as stored.
    assert acme == 7 * (235 + len(plain))


class _Reader:
    def __init__(self, size: int, fails: bool = False) -> None:
        self.size, self.fails = size, fails
        self.counted = 0

    async def estimate(self, org, window) -> int:
        self.counted += 1
        if self.fails:
            raise RuntimeError("store down")
        return self.size


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Reader]:
    """A fleet at the export table, a working audit key and a reader of each section."""

    async def fleet_at(ch, migration):
        return migration <= COMPLIANCE_EXPORTS_MIGRATION

    monkeypatch.setattr(pack.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(pack, "get_client", lambda: None)
    fake_audit_key(monkeypatch)
    readers = {s: _Reader(1024) for s in SECTIONS}
    monkeypatch.setattr(pack, "READERS", readers)
    return readers


def _input(**fields) -> ComplianceExportInput:
    return ComplianceExportInput(org="acme", since=SINCE, until=NOW + timedelta(days=1), **fields)


async def test_a_plan_estimates_each_file(ready) -> None:
    plan = await pack.prepare(_input(read_rows=True), now=NOW)
    assert plan.sections == SECTIONS and plan.estimates == dict.fromkeys(SECTIONS, 1024)
    assert plan.window.until == NOW
    assert plan.key_id == "ak-test0"


async def _no_holder(name: str) -> bool:
    assert name == "compliance.export:acme"
    return False


async def test_the_plan_names_the_stream_route_and_its_body(ready, monkeypatch) -> None:
    monkeypatch.setattr(pack.leases, "has_live_holder", _no_holder)
    monkeypatch.setattr(pack, "utc_now", lambda: NOW)
    out = await pack.handle_compliance_export(_input(sections=["erasures", "audit"]))
    assert [s.section for s in out.sections] == ["audit", "erasures"]
    assert out.estimated_bytes == 2048 and out.scope == "caller_reach"
    assert (out.role, out.scope_statement) == ("org_admin", SCOPE_STATEMENT)
    assert out.stream.path == PACK_PATH
    assert out.stream.body["until"] == "2026-06-01T12:00:00.000Z"
    assert out.stream.body["sections"] == ["erasures", "audit"]
    # The body is one the route takes.
    CompliancePackBody.model_validate(out.stream.body)
    # A default plan sends no sections: a replica of an older build streams its own default.
    default = await pack.handle_compliance_export(_input())
    assert "sections" not in default.stream.body and "read_rows" not in default.stream.body
    # Nor does it hold a key the op did not read: what a client adds to every op's body.
    added = {"consumer": "loom-ui", "namespace": "team", "unread": 1}
    sent = ComplianceExportInput.model_validate({**_input().model_dump(mode="json"), **added})
    stamped = await pack.handle_compliance_export(sent)
    assert not set(added) & set(stamped.stream.body)
    CompliancePackBody.model_validate(stamped.stream.body)


async def test_an_org_admin_who_is_a_platform_admin_plans_an_org_admins_pack(
    ready, monkeypatch
) -> None:
    """A token holding org_admin and platform_admin plans the org admin's pack: its role and
    sentence, and no section of the deployment's own."""
    monkeypatch.setattr(pack.leases, "has_live_holder", _no_holder)
    both = principal(
        "org_admin", "platform_admin", org="acme", namespaces=("*",), service_account=False
    )
    with acting_as(both):
        out = await pack.handle_compliance_export(_input())
    assert (out.role, out.scope_statement) == ("org_admin", SCOPE_STATEMENT)
    assert [s.section for s in out.sections] == [s for s in SECTIONS if s != "reads"]


async def test_an_export_running_refuses_the_plan(ready, monkeypatch) -> None:
    async def holder(name: str) -> bool:
        return True

    monkeypatch.setattr(pack.leases, "has_live_holder", holder)
    with pytest.raises(PreconditionFailedError) as running:
        await pack.handle_compliance_export(_input())
    assert running.value.to_detail()["reason"] == "export_running"
    # Answered before the counts: no section was estimated.
    assert all(reader.counted == 0 for reader in ready.values())


async def test_a_lease_store_that_cannot_answer_refuses_the_plan_as_the_route(
    ready, monkeypatch
) -> None:
    """The plan's 503 is the stream route's for the same outage, with its wait, and is
    counted `failed` as the route counts it."""
    recorded: list[str] = []

    async def down(name: str) -> bool:
        raise ConnectionError("lease store down")

    monkeypatch.setattr(pack.leases, "has_live_holder", down)
    monkeypatch.setattr(
        pack, "record_compliance_export", lambda result, *_: recorded.append(result)
    )
    with pytest.raises(BackendUnavailableError) as refused:
        await pack.handle_compliance_export(_input())
    detail = refused.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("evidence_unavailable", 5)
    assert refused.value.message == pack.LEASE_TEXT
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert recorded == ["failed"]
    assert all(reader.counted == 0 for reader in ready.values())


async def test_a_pack_over_max_bytes_is_refused_with_each_files_estimate(ready, monkeypatch):
    monkeypatch.setattr(pack.settings, "compliance_export_max_bytes", 67_108_864)
    ready["audit"].size = 80 * 1024 * 1024
    with pytest.raises(ValidationError) as large:
        await pack.prepare(_input(), now=NOW)
    detail = large.value.to_detail()
    assert detail["reason"] == "pack_too_large" and detail["max_bytes"] == 67_108_864
    assert detail["sections"]["audit"] == 80 * 1024 * 1024
    assert "80.0 MiB" in large.value.message and "64.0 MiB" in large.value.message
    # The message reads in sizes, never a raw byte count.
    assert str(80 * 1024 * 1024) not in large.value.message


async def test_a_section_that_cannot_be_estimated_refuses_naming_it(ready) -> None:
    ready["erasures"].fails = True
    with pytest.raises(BackendUnavailableError) as down:
        await pack.prepare(_input(), now=NOW)
    assert down.value.to_detail()["reason"] == "evidence_unavailable"
    assert down.value.to_detail()["section"] == "erasures"
    assert isinstance(down.value.__cause__, RuntimeError)


async def test_a_section_that_fails_refuses_without_waiting_for_the_others(ready) -> None:
    """The first estimate that fails cancels the counts still running."""
    cancelled = asyncio.Event()

    class Slow(_Reader):
        async def estimate(self, org, window) -> int:
            try:
                await asyncio.Event().wait()  # a count that never ends
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return 0

    ready["audit"] = Slow(0)
    ready["erasures"].fails = True
    with pytest.raises(BackendUnavailableError) as down:
        async with asyncio.timeout(5):
            await pack.prepare(_input(), now=NOW)
    assert down.value.to_detail()["section"] == "erasures"
    assert cancelled.is_set()


async def test_no_audit_key_refuses_the_plan(ready, monkeypatch) -> None:
    async def unavailable():
        raise audit_keys.AuditKeyUnavailable()

    monkeypatch.setattr(audit_keys, "active", unavailable)
    with pytest.raises(BackendUnavailableError) as down:
        await pack.prepare(_input(), now=NOW)
    assert down.value.to_detail()["reason"] == "evidence_unavailable"
    assert down.value.message == pack.KEY_TEXT


async def test_a_key_the_journal_history_does_not_list_refuses_the_plan_naming_it(
    ready, monkeypatch
) -> None:
    """With a governance journal store, the key signs only once its history lists it, or
    is read at all: the refusal names the history, not the key."""

    async def unlisted() -> str:
        raise audit_signing.KeyNotInHistory("the key history does not list ak-2 yet")

    monkeypatch.setattr(audit_signing, "current_kid", unlisted)
    with pytest.raises(BackendUnavailableError) as down:
        await pack.prepare(_input(), now=NOW)
    assert down.value.to_detail()["reason"] == "evidence_unavailable"
    assert down.value.message == pack.HISTORY_TEXT


async def test_a_fleet_short_of_the_table_refuses_with_a_wait(ready, monkeypatch) -> None:
    async def behind(ch, migration):
        return False

    monkeypatch.setattr(pack.machines, "fleet_at", behind)
    with pytest.raises(OverloadedError) as rollout:
        await pack.prepare(_input(), now=NOW)
    assert rollout.value.to_detail()["reason"] == "rollout_incomplete"
