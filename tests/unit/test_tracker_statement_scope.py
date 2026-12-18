"""Every statement every tracker reader sends carries its table's scope: the item tables
bind the namespace's repositories, the restricted tables its audience, and no repository,
container or value is ever written into a statement. A restricted namespace with no
audience sends nothing at all."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.settings import settings
from server.tracker.domain import contract as rc
from server.tracker.domain.errors import AudienceRequired
from server.tracker.domain.scope import CONTAINER_TABLES
from server.tracker.store.source import TrackerSource, base
from server.tracker.store.source import contract_reports as reports
from tests.unit._tracker_statements import (
    INCIDENTS,
    ORG,
    READER_CALLS,
    REPO,
    SOURCE,
    Captured,
    RecordingGate,
    capture,
    configure,
    readers,
)
from tests.unit.test_tracker_sources import _full_schema

PUB, PRIV, NONE, VALUES = "tracker-pub", "tracker-priv", "tracker-none", "tracker-values"
CONTAINER, VALUE = "zz-sentinel/c1", "zz-sentinel-v"
RESTRICTED = {PRIV, NONE, VALUES}
NAMESPACES: dict[str, dict[str, Any]] = {
    PUB: {"repos": [REPO]},
    PRIV: {
        "repos": [REPO],
        "restricted": True,
        "audience": {"containers": [CONTAINER, INCIDENTS], "values": [VALUE]},
    },
    NONE: {"repos": [REPO], "restricted": True},
    VALUES: {"repos": [REPO], "restricted": True, "audience": {"values": [VALUE]}},
}
ITEM_TABLE = re.compile(r"\.github_(?:issues|prs)\b")


@pytest.fixture(autouse=True)
def _source(monkeypatch: pytest.MonkeyPatch) -> Any:
    configure(monkeypatch, NAMESPACES)
    # a source whose restricted tables hold a real `audience` column
    reports.mark_for_tests(SOURCE, rc.diff(SOURCE, "loom", _full_schema()))
    yield
    reports.reset_for_tests()


async def _all(monkeypatch: pytest.MonkeyPatch, ns: str) -> list[tuple[str, Captured]]:
    out: list[tuple[str, Captured]] = []
    for reader in sorted(READER_CALLS):
        statements, _ = await capture(monkeypatch, ns, reader, restricted=RESTRICTED)
        out.extend((reader, s) for s in statements)
    return out


def test_every_reader_has_a_call() -> None:
    assert set(READER_CALLS) == readers()


@pytest.mark.parametrize("ns", [PUB, PRIV])
async def test_every_item_statement_binds_the_repositories(monkeypatch, ns) -> None:
    sent = await _all(monkeypatch, ns)
    assert sum(bool(ITEM_TABLE.search(s.sql)) for _, s in sent) > 40
    for reader, s in sent:
        if ITEM_TABLE.search(s.sql):
            assert "{scope_repos:Array(String)}" in s.sql, reader
            assert s.params["scope_repos"] == [REPO], reader


async def test_every_restricted_table_statement_binds_the_audience(monkeypatch) -> None:
    sent = await _all(monkeypatch, PRIV)
    named = [
        (reader, s)
        for reader, s in sent
        if any(re.search(rf"\.{t}\b", s.sql) for t in sorted(CONTAINER_TABLES))
    ]
    assert len(named) >= 6
    for reader, s in named:
        assert "{scope_containers:" in s.sql or "{scope_values:" in s.sql, reader


async def test_no_repository_container_or_value_is_written_into_a_statement(monkeypatch) -> None:
    sent = await _all(monkeypatch, PRIV)
    for reader, s in sent:
        for secret in (REPO, CONTAINER, VALUE):
            assert secret not in s.sql, (reader, secret)
    bound = [json for _, s in sent for json in [repr(s.params)]]
    for secret in (REPO, CONTAINER, VALUE):
        assert any(secret in b for b in bound), secret


@pytest.mark.parametrize("reader", sorted(READER_CALLS))
async def test_a_restricted_namespace_without_an_audience_sends_nothing(
    monkeypatch, reader
) -> None:
    statements, error = await capture(monkeypatch, NONE, reader, restricted=RESTRICTED)
    assert statements == []
    assert isinstance(error, AudienceRequired) and error.lacking == ["audience"]
    assert "tracker.source" not in str(error) and "Edit audience" in str(error)


async def test_a_restricted_leg_the_audience_does_not_reach_is_not_read(monkeypatch) -> None:
    # values only, and no audience column for them to match: no restricted table is reached
    reports.reset_for_tests()
    gate = RecordingGate(RESTRICTED)
    monkeypatch.setattr(base, "_gate", gate)
    source = TrackerSource(ORG, VALUES)
    await source._resolve_ids(
        ["00000000-0000-0000-0000-000000000001"],
        {"core_incident", "support_case", "github_issue"},
        tag="resolve",
    )
    (s,) = gate.statements
    assert "github_issues" in s.sql and "core_incidents" not in s.sql
    assert "support_cases" not in s.sql
    # every leg refused: nothing is read
    gate.statements.clear()
    assert await source._resolve_ids(["x"], {"core_incident"}, tag="resolve") == []
    assert gate.statements == []


async def test_a_changed_audience_is_read_again_and_an_unchanged_one_is_cached(
    monkeypatch,
) -> None:
    async def sent(n: int) -> int:
        statements, _ = await capture(
            monkeypatch, PRIV, "escalations_in_area", restricted=RESTRICTED
        )
        return len(statements)

    assert await sent(1) == 1
    assert await sent(2) == 0  # the same scope: served from the cache
    widened = {**NAMESPACES[PRIV], "audience": {"containers": [CONTAINER, "acme/cases"]}}
    import json

    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        json.dumps(
            {
                "sources": json.loads(settings.tracker_sources_json)["sources"],
                "namespaces": {
                    **{ns: {"source": SOURCE, **spec} for ns, spec in NAMESPACES.items()},
                    PRIV: {"source": SOURCE, **widened},
                },
            }
        ),
    )
    statements, _ = await capture(monkeypatch, PRIV, "escalations_in_area", restricted=RESTRICTED)
    assert len(statements) == 1
    assert statements[0].params["scope_containers"] == ["acme/cases", CONTAINER]
