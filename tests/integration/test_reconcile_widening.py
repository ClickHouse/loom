"""The widening side of `loom reconcile` on real stores (`server/cli/journal_widening.py`), run
in this process under the ClickHouse authority on orgs of the test's own.

A widening change the restored tables lack gets one `governance.restore_not_reapplied` audit
event, read back from `loom.audit_log`: filed on its namespace, on its org, which also takes
a change of a namespace the restore lacks (naming neither that namespace nor the row), or on
the deployment, with ids in its subject and no value, and written once however often the
same restore is reconciled. The decision is taken from the restored table, never from the
outbox: a drained outbox row whose grant the table lacks gets its event, and a grant the
table holds gets none. A document move writes no widening record, so it gets no event. A
change the deployment's configuration made is reported as re-applied from configuration,
with no event. A backup from before the journal's coverage start names its window.

The journal is a bucket store whose objects are held in memory (`tests/fixtures/governance`),
signed and sealed as on a bucket. The outbox rows a case drains are its own org's: the
session's outbox holds every test's rows.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.cli import journal_replay, journal_widening
from server.cli.journal_replay import JournalRun
from server.core import governance_journal
from server.core import governance_journal_store as journal_store
from server.core.ch import CHClient, quorum_writes
from server.core.governance_fields import UNREAD
from server.core.store import governance_outbox
from server.settings import settings
from tests.fixtures.governance import MemoryJournalStore, genesis_pending, journal_env
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

GRANTS = "loom.namespace_grants"
NAMESPACE = "team"
COVERED = "2026-01-01T00:00:00.000000Z"
# The backup's point, and when the changes it lacks were made.
POINT = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
CHANGED = POINT + timedelta(minutes=30)
# The keys an event's subject holds: ids and the redo, never a value.
SUBJECT_KEYS = {
    "restore_id",
    "record_id",
    "entry",
    "seq",
    "kind",
    "change_id",
    "committed_at",
    "fields",
    "ids",
    "label",
    "control",
    "redo",
    "self_service",
    "part",
    "checked",
    "reverses",
    "superseded_by",
    "namespace_missing",
}


def _ns(at: datetime) -> int:
    return int(at.timestamp() * 10**9)


def _grant(org: str, namespace: str = NAMESPACE, subject: str = "public") -> dict[str, Any]:
    """An active viewer grant as `grants.create` writes it, after the point."""
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": "viewer",
        "granted_by": "owner@example.com",
        "granted_at": CHANGED.replace(tzinfo=None),
        "revoked_at": None,
        "version": _ns(CHANGED),
        "status": "active",
    }


def _changes(
    table: str, pairs: Sequence[tuple[Mapping[str, Any] | None, Mapping[str, Any]]]
) -> list[governance_journal.Change]:
    """The widening records a governed write of `pairs` commits."""
    restrictive, widening = governance_journal._changes(
        table, list(pairs), actor="owner@example.com", default=UNREAD
    )
    assert not restrictive and widening
    return widening


def _outbox_rows(
    changes: Sequence[governance_journal.Change], at: datetime
) -> list[dict[str, Any]]:
    """The changes' outbox rows as `governance_outbox.read_since` returns them."""
    return [{**governance_journal._row(c, n), "committed_at": at} for n, c in enumerate(changes)]


async def _journal(
    rows: Sequence[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, *, covered: str = COVERED
) -> MemoryJournalStore:
    """A journal holding its genesis, covering changes from `covered`, then `rows`."""
    st = MemoryJournalStore()
    genesis = genesis_pending(journal_env(monkeypatch), coverage_start=covered)
    await st.append([genesis, *(journal_store.Pending.from_row(r) for r in rows)])
    return st


def _run(st: journal_store.JournalStore, *, read_only: bool = False) -> JournalRun:
    points = journal_replay.parse_points([POINT.isoformat()])
    report = journal_replay.new_report("clickhouse", points, apply=True, store=st.kind)
    return JournalRun(points, report, st, read_only=read_only)


async def _reconciled(st: journal_store.JournalStore, ch: CHClient) -> JournalRun:
    run = _run(st)
    assert await run.prepare("clickhouse") == 0
    await run.read_widening_heads("clickhouse", ch=ch)
    assert await run.replay("clickhouse", apply=True, ch=ch) == 0
    return run


def _events(ch_client: Any, run: JournalRun, *orgs: str) -> list[dict[str, Any]]:
    """The events this restore wrote under `orgs`, by request id. Every case of the module
    reconciles the same restore, each on orgs of its own."""
    restore = journal_widening.restore_id(run.report.restored, run.points)
    result = ch_client.query(
        "SELECT org, namespace, actor, subject, request_id FROM loom.audit_log "
        "WHERE event_type = {e:String} AND startsWith(request_id, {p:String}) "
        "AND ts >= {since:DateTime64(3)} AND org IN {orgs:Array(String)} ORDER BY request_id",
        parameters={
            "e": journal_widening.EVENT,
            "p": f"{restore}:",
            "since": POINT.replace(tzinfo=None),
            "orgs": list(orgs),
        },
        settings={"select_sequential_consistency": 1},
    )
    rows = [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]
    return [{**r, "subject": json.loads(r["subject"])} for r in rows]


@pytest.fixture
def clickhouse_only(monkeypatch: pytest.MonkeyPatch, ch_target_required: None) -> Iterator[None]:
    """This process under the ClickHouse authority, with a journal store, whatever the
    server under test runs."""
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "governance_journal_store", "bucket")
    yield


@pytest.fixture
async def ch() -> AsyncIterator[CHClient]:
    client = CHClient()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


def _register(ch_client: Any, org: str, *namespaces: str) -> None:
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch_client.insert(
        "loom.namespaces",
        [[org, ns, "owner@example.com", True, "standard", now, now] for ns in namespaces],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "active",
            "classification",
            "created_at",
            "updated_at",
        ],
    )


async def test_each_lost_widening_change_has_one_event_filed_where_its_change_was(
    clickhouse_only: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the backup a `public` grant on the namespace, a grant on a namespace the
    restore lacks, an org admin and a lifted token revocation were made, and the restored
    tables hold none of them. Each gets its event: on the namespace, on the org naming
    neither the missing namespace nor the row, on the org and on the deployment. A second
    run of the same restore writes none again."""
    org = unique_org("widen-filing")
    _register(ch_client, org, NAMESPACE)
    jti = f"{org}-token"
    revoked = {
        "jti": jti,
        "revoked_at": (POINT - timedelta(days=1)).replace(tzinfo=None),
        "expires_at": (POINT + timedelta(days=30)).replace(tzinfo=None),
        "issued_before": (POINT - timedelta(hours=2)).replace(tzinfo=None),
        "version": _ns(POINT - timedelta(days=1)),
    }
    ch_client.insert("loom.revoked_tokens", [list(revoked.values())], column_names=list(revoked))
    admin = {
        "org": org,
        "subject": "eve@example.com",
        "granted_at": CHANGED.replace(tzinfo=None),
        "revoked_at": None,
        "version": _ns(CHANGED),
    }
    lifted = {**revoked, "issued_before": (POINT - timedelta(hours=3)).replace(tzinfo=None)}
    changes = [
        *_changes(GRANTS, [(None, _grant(org))]),
        *_changes(GRANTS, [(None, _grant(org, "gone"))]),
        *_changes("loom.org_admins", [(None, admin)]),
        *_changes("loom.revoked_tokens", [(revoked, lifted)]),
    ]
    st = await _journal(_outbox_rows(changes, CHANGED), monkeypatch)

    run = await _reconciled(st, ch)
    filed = [(w.kind, *w.filed, w.namespace_missing, w.event) for w in run.report.widening]
    assert filed == [
        ("namespace_grants", org, NAMESPACE, "", "written"),
        ("namespace_grants", org, "-", "gone", "written"),
        ("org_admins", org, "-", "", "written"),
        ("revoked_tokens", "-", "-", "", "written"),
    ]
    events = _events(ch_client, run, org, "-")
    by_kind = {e["subject"]["kind"]: e for e in events}
    assert len([e for e in events if e["org"] == org]) == 3
    assert (by_kind["revoked_tokens"]["org"], by_kind["revoked_tokens"]["namespace"]) == ("-", "-")
    # The org's admins read it, and may not read the namespace or what it holds.
    [missing] = [e for e in events if e["subject"]["namespace_missing"]]
    assert (missing["org"], missing["namespace"]) == (org, "-")
    assert missing["subject"]["ids"] == {} and "gone" not in json.dumps(missing["subject"])
    for event in events:
        assert set(event["subject"]) == SUBJECT_KEYS, event["subject"]
        assert event["actor"] == "loom-reconcile"
    # Ids only: the token's key, never the time its revocation was lowered to.
    token = by_kind["revoked_tokens"]["subject"]
    assert token["ids"] == {"jti": jti} and token["fields"] == ["issued_before"]
    assert lifted["issued_before"].isoformat()[:16] not in json.dumps(token)

    again = await _reconciled(st, ch)
    assert [w.event for w in again.report.widening] == ["already written"] * 4
    assert len(_events(ch_client, again, org, "-")) == len(events)


async def test_the_restored_table_decides_and_never_the_outbox(
    clickhouse_only: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup copies its tables one after another. A grant the outbox restored a row of
    and the grants table lacks gets its event; a grant the table holds with no outbox row
    or record gets none."""
    org = unique_org("widen-outbox")
    _register(ch_client, org, NAMESPACE)
    held = _grant(org, subject="ada@example.com")
    ch_client.insert(GRANTS, [list(held.values())], column_names=list(held))
    lost = _changes(GRANTS, [(None, _grant(org, subject="bob@example.com"))])
    rows = [governance_journal._row(c, n) for n, c in enumerate(lost)]
    with quorum_writes():
        await governance_outbox.insert_ch(rows, ch=ch)
    read = journal_replay._missing_rows

    async def ours(st: Any, *, in_pg: bool, ch: Any) -> list[dict[str, Any]]:
        return [r for r in await read(st, in_pg=in_pg, ch=ch) if r["org"] == org]

    monkeypatch.setattr(journal_replay, "_missing_rows", ours)
    # A drill's run: it appends nothing to the journal, and takes no lease to.
    run = _run(await _journal([], monkeypatch), read_only=True)
    assert await run.prepare("clickhouse") == 0
    assert await run.drain(apply=True, ch=ch) == 0
    assert run.report.drained == {"namespace_grants": 1}
    await run.read_widening_heads("clickhouse", ch=ch)
    assert await run.replay("clickhouse", apply=True, ch=ch) == 0
    [listed] = run.report.widening
    assert (listed.record_id, listed.seq, listed.ids) == (
        rows[0]["record_id"],
        0,
        {"subject": "bob@example.com"},
    )
    [event] = _events(ch_client, run, org)
    assert (event["org"], event["namespace"]) == (org, NAMESPACE)
    assert event["subject"]["ids"] == {"subject": "bob@example.com"}


async def test_a_document_move_gets_no_event(
    clickhouse_only: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move of 30 documents to a wider collection records the removal from where each
    was, and no widening record: the copy where it went is the row a restore lacks. The
    run lists the 30 removals and writes no event."""
    org = unique_org("widen-move")
    moved = [
        governance_journal.removal_change(
            "knowledge.move.source",
            org=org,
            namespace="restricted-k",
            body={"addresses": [f"{i:064x}"], "doc_id": f"doc-{i}"},
            actor="owner@example.com",
        )
        for i in range(30)
    ]
    st = await _journal(_outbox_rows(moved, CHANGED), monkeypatch)
    run = _run(st)
    assert await run.prepare("clickhouse") == 0
    await run.read_widening_heads("clickhouse", ch=ch)
    await run.replay("clickhouse", apply=True, ch=ch)
    assert [r.kind for r in run.report.restrictive] == ["knowledge.move.source"] * 30
    assert run.widening == [] and run.report.widening == []
    assert _events(ch_client, run, org) == []


async def test_a_change_the_configuration_made_is_reported_as_made_again_with_no_event(
    clickhouse_only: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the backup an operator entry opened its repository to `public` at configuration
    generation 3, journalled under the configuration as the step that applies the entries
    writes it, and the restored table lacks it. The configuration writes it again at the
    next start: the report lists it as re-applied from configuration at that generation,
    and no event is written."""
    from server.code.app.index import audience_config
    from server.code.store.index import code_repo_audience

    org = unique_org("widen-config")
    row = code_repo_audience.new_row(
        org, NAMESPACE, ["public"], source="config", generation=3, digest="digest-3"
    )
    with governance_journal.configuration(audience_config.ACTOR, 3):
        changes = _changes(code_repo_audience.TABLE, [(None, row)])
    run = await _reconciled(await _journal(_outbox_rows(changes, CHANGED), monkeypatch), ch)
    [held] = run.report.configuration
    assert (held.org, held.namespace, held.kind, held.generation) == (
        org,
        NAMESPACE,
        "code_repo_audience",
        "3",
    )
    assert run.report.widening == []
    assert _events(ch_client, run, org) == []


async def test_a_backup_from_before_the_journals_coverage_names_its_window(
    clickhouse_only: None, ch: CHClient, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal covers changes from after the backup's point: a change between them is
    in no record. The window is in the report, the recovery target is not met and the run
    exits 3; the change the journal does hold still gets its event."""
    org = unique_org("widen-coverage")
    _register(ch_client, org, NAMESPACE)
    covered = POINT + timedelta(minutes=10)
    rows = _outbox_rows(_changes(GRANTS, [(None, _grant(org))]), CHANGED)
    st = await _journal(rows, monkeypatch, covered=journal_store.format_time(covered))
    run = await _reconciled(st, ch)
    [window] = run.report.uncovered
    assert window.end == covered and window.start < POINT
    assert not run.report.recovery_target_met
    assert run.exit_code(0) == 3
    assert [w.event for w in run.report.widening] == ["written"]
    assert len(_events(ch_client, run, org)) == 1
