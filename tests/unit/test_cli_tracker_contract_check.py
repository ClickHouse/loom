"""`loom tracker-contract-check --json`: stdout is the JSON document alone —
an unconfigured or unreachable source is reported on stderr and fails the
exit code — and the tracker client is closed on every path."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import pytest

from server.cli import tracker


def test_json_stdout_parses_when_sources_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.tracker.app import contract
    from server.tracker.domain import sources
    from server.tracker.store.source import qa_intel

    closed: list[bool] = []

    async def _close() -> None:
        closed.append(True)

    async def _check(name: str, database: str) -> None:
        raise ConnectionError("refused")

    eps = {"down": SimpleNamespace(database="d1"), "nocred": SimpleNamespace(database="d2")}
    monkeypatch.setattr(sources, "endpoints", lambda: eps)
    monkeypatch.setattr(
        "server.tracker.domain.sources.credential_configured", lambda name: name == "down"
    )
    monkeypatch.setattr(qa_intel, "close", _close)
    monkeypatch.setattr(contract, "check", _check)

    args = argparse.Namespace(source="", namespace="", json=True)
    assert tracker._cmd_tracker_contract_check(args) == 1
    out, err = capsys.readouterr()
    assert json.loads(out) == {}
    assert "down (d1): UNAVAILABLE" in err and "nocred: not configured" in err
    assert closed == [True]


def test_the_check_names_the_tables_a_hidden_catalogue_refused_or_left_unknown() -> None:
    """A refused optional table and the undescribed ones each get a line, apart from the
    absent tables, which no line names."""
    from server.tracker.domain import contract as rc

    rep = rc.diff(
        "widgets",
        "loom_qa",
        {},
        refused=["checks"],
        undescribed=["component_risk_snapshot", "core_incidents"],
    )
    lines = tracker._render_contract_report(rep)
    assert "  optional refused to this credential: checks" in lines
    assert "  optional not described (unknown): component_risk_snapshot, core_incidents" in lines


def _source_with_two_private_namespaces(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Source `src`, whose private namespace `tracker-w` declares an audience and
    `tracker-n` none; the source holds rows of `acme/widgets` only. Returns each
    `admin` the check was called with."""
    from server.tracker.app import contract
    from server.tracker.app import sources as tsources
    from server.tracker.domain import contract as rc
    from server.tracker.domain import sources
    from server.tracker.domain.scope import Audience
    from server.tracker.domain.sources import NamespaceEntry
    from server.tracker.store.source import qa_intel, source_health
    from tests.unit.test_tracker_sources import _full_schema

    async def _close() -> None:
        return None

    async def _check(name: str, database: str) -> rc.ContractReport:
        return rc.diff(name, database, _full_schema())

    async def _present(credential, database, report, containers, *, max_execution_s):
        return {"acme/widgets"} & set(containers)

    entries = {
        "tracker-w": NamespaceEntry(
            namespace="tracker-w",
            source="src",
            repos=("acme/widgets",),
            restricted=True,
            audience=Audience(containers=["acme/widgets", "acme/gone"], values=["widgets"]),
        ),
        "tracker-n": NamespaceEntry(
            namespace="tracker-n", source="src", repos=("acme/billing",), restricted=True
        ),
        "tracker-p": NamespaceEntry(
            namespace="tracker-p", source="src", repos=("acme/widgets",), restricted=False
        ),
    }
    monkeypatch.setattr(sources, "endpoints", lambda: {"src": SimpleNamespace(database="db")})
    monkeypatch.setattr(sources, "credential_configured", lambda name: True)
    monkeypatch.setattr(sources, "namespace_entries", lambda: entries)
    monkeypatch.setattr(qa_intel, "close", _close)
    monkeypatch.setattr(contract, "check", _check)
    monkeypatch.setattr(source_health, "containers_present", _present)
    admins: list[bool] = []
    real = tsources.audience_check

    async def _spy(*a, admin: bool, **k):
        admins.append(admin)
        return await real(*a, admin=admin, **k)

    monkeypatch.setattr(tsources, "audience_check", _spy)
    return admins


def test_each_private_namespace_gets_a_line_and_one_without_an_audience_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    admins = _source_with_two_private_namespaces(monkeypatch)
    args = argparse.Namespace(source="", namespace="", json=False)
    assert tracker._cmd_tracker_contract_check(args) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[-3:] == [
        "  audience tracker-n: FAIL, declares no audience; it serves nothing",
        "  audience tracker-w: OK (containers 2, values 1)",
        "    unmatched: acme/gone",
    ]
    # the operator holds the credential: every namespace's containers are named
    assert admins == [True, True]


def test_the_json_report_lists_the_audiences_beside_the_contract(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _source_with_two_private_namespaces(monkeypatch)
    args = argparse.Namespace(source="", namespace="", json=True)
    assert tracker._cmd_tracker_contract_check(args) == 1
    report = json.loads(capsys.readouterr().out)["src"]
    assert report["ok"] is True
    n, w = report["audiences"]
    assert (n["namespace"], n["declared"], n["ok"]) == ("tracker-n", False, False)
    assert (w["namespace"], w["ok"], w["unmatched_containers"]) == (
        "tracker-w",
        True,
        ["acme/gone"],
    )
    assert w["tables"]["support_cases"] == "containers+values"
    # one namespace: only its line
    args = argparse.Namespace(source="", namespace="tracker-w", json=True)
    assert tracker._cmd_tracker_contract_check(args) == 0
    assert [a["namespace"] for a in json.loads(capsys.readouterr().out)["src"]["audiences"]] == [
        "tracker-w"
    ]
