"""The hourly count of overdue credentials (`credential_upkeep`) and its gauge: it counts the
registry's listed entries only, their rows in force alone, each by the age `credentials.list`
shows, and each org's live consents through the consent store; it reads no value, counts
nothing while `credential_max_age_days` is 0, and its reading stops once it is older than two
of the worker's intervals."""

from __future__ import annotations

import base64
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.consent import Consent
from server.core.sealed_columns import STORED, SealedColumn
from server.identity.store import credentials as store
from server.identity.workers import credential_upkeep as upkeep
from server.observability import credential_age
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

NOW = datetime(2026, 3, 1, tzinfo=UTC)


def _head(at: datetime) -> str:
    """The first 12 characters of a token made at `at`."""
    raw = b"\x80" + int(at.timestamp()).to_bytes(8, "big") + b"\x00" * 3
    return base64.urlsafe_b64encode(raw).decode()[:12]


SEALED = SealedColumn(
    "loom.t",
    "c",
    "p",
    ("org", "name"),
    kind="repository",
    owner_scope="namespace",
    namespace="namespace",
)
CONNECTED = SealedColumn(
    "loom.a", "c", "p", ("org", "subject"), kind="connected_account", age_from="connected_at"
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    pages: dict[str, list[dict[str, Any]]] = {
        "loom.t": [
            {"key": ("acme", "a"), "head": _head(NOW - timedelta(days=40)), "age_from": None},
            {"key": ("acme", "b"), "head": _head(NOW - timedelta(days=3)), "age_from": None},
        ],
        "loom.a": [
            # Refreshed today, which reseals it; connected 40 days back.
            {"key": ("acme", "ana"), "head": _head(NOW), "age_from": NOW - timedelta(days=40)},
            # A zero connection time is no age, as the list reads it: never overdue.
            {"key": ("acme", "bo"), "head": _head(NOW), "age_from": datetime(1970, 1, 1)},
        ],
    }
    calls: list[dict[str, Any]] = []
    sources = [store.Source(SEALED, False), store.Source(CONNECTED, False)]

    async def entry_page(source: store.Source, **kw: Any) -> list[dict[str, Any]]:
        calls.append({"table": source.entry.table, **kw})
        return pages[source.entry.table]

    async def live_orgs() -> list[str]:
        return ["acme"]

    async def listing(
        org: str, *, persons: Any, view: Any, after: tuple[str, str, str], limit: int
    ) -> tuple[list[Consent], bool]:
        """Every consent of the org, uncut, one a page."""
        assert (org, persons, view) == ("acme", None, None)
        consents = [
            Consent("acme", "b", person, person, (("n", "viewer"),), granted, NOW, False)
            for person, granted in (("ana", NOW - timedelta(days=31)), ("bo", NOW))
        ]
        found = [c for c in consents if (c.bot, c.person, c.consent_id) > after]
        world["consent_pages"] += 1
        return found[:1], len(found) > 1

    world: dict[str, Any] = {"calls": calls, "consent_pages": 0}
    monkeypatch.setattr(upkeep.store, "sources", lambda: sources)
    monkeypatch.setattr(upkeep.store, "entry_page", entry_page)
    monkeypatch.setattr(upkeep.consent, "live_orgs", live_orgs)
    monkeypatch.setattr(upkeep.consent, "listing", listing)
    monkeypatch.setattr(upkeep, "utc_now", lambda: NOW)
    monkeypatch.setattr(upkeep, "record_pass", lambda _name: contextlib.nullcontext())
    kept: list[str] = []
    kept_kids: list[Any] = []

    async def ensure(*, keep: Any) -> None:
        kept.append("audit_key")
        kept_kids.append(keep)

    async def signing_kid() -> str | None:
        return None

    monkeypatch.setattr(upkeep.audit_keys, "ensure", ensure)
    monkeypatch.setattr(upkeep.journal_store, "signing_kid", signing_kid)
    credential_age.forget()
    world["kept"] = kept
    world["kept_kids"] = kept_kids
    yield world
    credential_age.forget()


async def test_the_pass_counts_each_kind_by_the_age_the_list_shows(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]
) -> None:
    monkeypatch.setattr(settings, "credential_max_age_days", 30)
    result = await upkeep.run_pass()
    assert credential_age.readings() == {"repository": 1, "connected_account": 1, "delegation": 1}
    assert (result.counted, result.overdue) == (6, 3)
    # Every org's rows, no value read, keyset by key; the consents a page at a time.
    assert {(c["org"], c["values"]) for c in world["calls"]} == {(None, False)}
    assert world["consent_pages"] == 2


async def test_no_limit_counts_nothing_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]
) -> None:
    monkeypatch.setattr(settings, "credential_max_age_days", 0)
    result = await upkeep.run_pass()
    assert credential_age.readings() == {"repository": 0, "connected_account": 0, "delegation": 0}
    assert result.overdue == 0 and world["calls"] == []


@pytest.mark.parametrize(
    "root, signer, due",
    [
        ("none", False, False),
        ("unavailable", False, False),
        ("ready", False, True),
        ("ready", True, False),
    ],
)
async def test_only_a_ready_sealing_root_and_missing_signer_skip_the_boot_stagger(
    monkeypatch: pytest.MonkeyPatch, root: str, signer: bool, due: bool
) -> None:
    async def key_ready() -> bool:
        assert root == "ready"
        return signer

    monkeypatch.setattr(upkeep.secrets_at_rest, "sealing_state", lambda: root)
    monkeypatch.setattr(upkeep.audit_keys, "ready", key_ready)
    assert await upkeep.first_pass_due() is due


async def test_each_pass_keeps_the_audit_key_first_and_counts_when_that_fails(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]
) -> None:
    """Fails when a pass skips the audit key (no deployment would get its first key, nor
    blank a retired one), or when a store that refuses it stops the count."""
    monkeypatch.setattr(settings, "credential_max_age_days", 30)
    await upkeep.run_pass()
    assert world["kept"] == ["audit_key"]

    async def refused(**_kw: Any) -> None:
        raise ConnectionError("store down")

    monkeypatch.setattr(upkeep.audit_keys, "ensure", refused)
    result = await upkeep.run_pass()
    assert result.overdue == 3


async def test_a_pass_with_no_sealing_root_keeps_no_audit_key(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]
) -> None:
    """Fails when a deployment with no sealing root, which stores nothing, tries the audit
    key each pass and logs its refusal."""
    monkeypatch.setattr(settings, "sealing_secret", "")
    monkeypatch.setattr(settings, "sealing_kms_key", "")
    monkeypatch.setattr(settings, "credential_max_age_days", 30)
    result = await upkeep.run_pass()
    assert world["kept"] == [] and result.overdue == 3


@pytest.mark.parametrize(
    ("signer", "keep"),
    [("kid-1", ("kid-1",)), (None, ()), (ConnectionError("bucket down"), None)],
    ids=["journal-signs", "no-journal", "journal-unread"],
)
async def test_the_key_the_governance_journal_signs_under_is_kept(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any], signer: Any, keep: Any
) -> None:
    """Fails when a pass blanks the private part the journal still needs to co-sign the
    record of a rotation, or blanks any key while the journal could not be read."""

    async def signing_kid() -> str | None:
        if isinstance(signer, Exception):
            raise signer
        return signer

    monkeypatch.setattr(upkeep.journal_store, "signing_kid", signing_kid)
    await upkeep.run_pass()
    assert world["kept_kids"] == [keep]


def test_a_reading_older_than_two_intervals_stops_reporting() -> None:
    credential_age.set_overdue({"source": 2}, at=100.0)
    assert credential_age.readings(now=100.0 + credential_age.FRESH_FOR_S - 1) == {"source": 2}
    assert credential_age.readings(now=100.0 + credential_age.FRESH_FOR_S) == {}
    credential_age.forget()
    assert credential_age.readings() == {}


def test_a_reading_lasts_two_of_the_workers_registered_intervals() -> None:
    """Fails when the registry's interval and the gauge's drift apart: the gauge would go
    stale between passes and the alert's series would drop."""
    from server.workers import registry

    assert registry.worker_spec(upkeep.WORKER).interval_seconds == credential_age.INTERVAL_S
    assert credential_age.FRESH_FOR_S == 2 * credential_age.INTERVAL_S


def test_the_gauge_reports_by_kind_only_where_the_workers_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.workers import leader

    credential_age.set_overdue({"source": 2, "repository": 0}, at=credential_age.time.monotonic())
    monkeypatch.setattr(leader, "current", lambda: None)
    points = credential_age.reading(None)
    assert sorted((p.value, p.attributes["kind"]) for p in points) == [
        (0, "repository"),
        (2, "source"),
    ]
    monkeypatch.setattr(leader, "current", lambda: SimpleNamespace(fresh=lambda: False))
    assert credential_age.reading(None) == []
    credential_age.forget()


def test_a_listed_entry_alone_is_counted() -> None:
    assert all(s.entry.listed for s in store.sources())


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_retired_key_and_a_replaced_configuration_are_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a value kept for no use is counted, on the real statements: a rotation
    retires the old signing key or audit key and a save replaces the model configuration,
    and none of them would clear the mark (a retired audit key keeps its private half a
    day)."""
    old = _head(NOW - timedelta(days=40)) + "x" * 20
    local = LocalCH(
        ddl("signing_keys"),
        ddl("audit_keys"),
        ddl("provider_configuration"),
        "INSERT INTO loom.signing_keys (kid, algorithm, sealed_key, activate_at, retired_at) "
        f"VALUES ('k-new', 'RS256', '{old}', '2026-01-01 00:00:00', NULL), "
        f"('k-old', 'RS256', '{old}', '2025-01-01 00:00:00', '2026-01-01 00:00:00'), "
        f"('default', 'HS256', '{old}', '2025-01-01 00:00:00', NULL)",
        "INSERT INTO loom.audit_keys (kid, sealed_private, public_key, activate_at, retired_at) "
        f"VALUES ('a-new', '{old}', 'p', '2026-01-01 00:00:00', NULL), "
        f"('a-old', '{old}', 'p', '2025-01-01 00:00:00', '2026-02-28 12:00:00')",
        "INSERT INTO loom.provider_configuration (config_id, state, envelope, version) VALUES "
        f"('00000000-0000-4000-8000-000000000001', 'active', '{old}', 1), "
        f"('00000000-0000-4000-8000-000000000002', 'active', '{old}', 2), "
        f"('00000000-0000-4000-8000-000000000003', 'queued', '{old}', 3)",
    )
    deployment = [
        store.Source(e, False)
        for e in STORED
        if e.listed and e.kind in ("signing_key", "audit_key", "model_provider")
    ]

    async def no_orgs() -> list[str]:
        return []

    monkeypatch.setattr(upkeep.store, "sources", lambda: deployment)
    monkeypatch.setattr(store, "_default_client", lambda: local)
    monkeypatch.setattr(upkeep.consent, "live_orgs", no_orgs)
    monkeypatch.setattr(upkeep, "utc_now", lambda: NOW)
    monkeypatch.setattr(upkeep, "record_pass", lambda _name: contextlib.nullcontext())
    monkeypatch.setattr(settings, "credential_max_age_days", 30)
    credential_age.forget()
    try:
        result = await upkeep.run_pass()
        readings = credential_age.readings()
    finally:
        credential_age.forget()
    # The keys in force and the committed configuration alone: not the retired keys, the
    # replaced save or the pending one.
    assert readings == {"signing_key": 1, "audit_key": 1, "model_provider": 1, "delegation": 0}
    assert result.counted == 3
