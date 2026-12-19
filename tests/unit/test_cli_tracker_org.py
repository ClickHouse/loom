"""The `loom tracker-*` commands act in one org: the one `--org` names, else the one org
the tracker configuration names, the registry's rows included once a connected command
has read them. A configuration of several orgs, or of none, needs `--org`, and a source
or namespace is looked up in that org alone."""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

import pytest

import server.tracker.domain.sources as qs
from server.cli import tracker
from server.settings import settings
from server.tracker.app import registry_sources

ENDPOINT = {"host": "db.example.com", "database": "record"}


@pytest.fixture(autouse=True)
def _no_registry() -> Any:
    qs.set_registered([])
    yield
    qs.set_registered([])
    qs.reset_for_tests()


def _configure(monkeypatch: pytest.MonkeyPatch, namespaces: dict[str, Any]) -> None:
    sources = {"rec-a": ENDPOINT, "rec-b": ENDPOINT}
    monkeypatch.setattr(
        settings, "tracker_sources_json", json.dumps({"sources": sources, "namespaces": namespaces})
    )
    monkeypatch.setattr(settings, "tracker_self_service_enabled", False)
    qs.reset_for_tests()


_ACME = {"tracker-a": {"org": "acme", "source": "rec-a"}}
_GLOBEX = {"tracker-b": {"org": "globex", "source": "rec-b"}}


def test_org_is_the_named_one_else_the_one_the_configuration_names(monkeypatch) -> None:
    _configure(monkeypatch, _ACME)
    assert tracker.tracker_org_of(argparse.Namespace(org="")) == "acme"
    assert tracker.tracker_org_of(argparse.Namespace(org="globex")) == "globex"
    assert tracker.tracker_org_of(argparse.Namespace()) == "acme"


@pytest.mark.parametrize(
    ("namespaces", "said"),
    [
        (
            {**_ACME, **_GLOBEX},
            "tracker sources in several orgs; pass --org (one of: acme, globex)",
        ),
        ({}, "no tracker source is configured; pass --org"),
    ],
)
def test_several_orgs_or_none_need_org(
    monkeypatch, capsys, namespaces: dict[str, Any], said: str
) -> None:
    _configure(monkeypatch, namespaces)
    with pytest.raises(SystemExit) as stopped:
        tracker.tracker_org_of(argparse.Namespace(org=""))
    assert stopped.value.code == 2
    assert said in capsys.readouterr().err
    assert tracker.tracker_org_of(argparse.Namespace(org="globex")) == "globex"


def _row(org: str, name: str, namespace: str) -> qs.DbSource:
    return qs.DbSource(
        org=org,
        name=name,
        host="db.example.com",
        port=8443,
        secure=True,
        database="record",
        user="reader",
        password="pw",
        namespaces={namespace: {}},
    )


def _connected(
    monkeypatch: pytest.MonkeyPatch, rows: list[qs.DbSource], checked: list[tuple[str, ...]]
) -> None:
    """`run_connected` on no store: the registry read installs `rows`, and the cell's
    check records the orgs it is asked for."""

    async def refresh(**_kw: Any) -> list[qs.DbSource]:
        qs.set_registered(rows)
        return rows

    async def check(*, orgs: Any = None, **_kw: Any) -> None:
        checked.append(tuple(orgs or ()))

    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(registry_sources, "refresh_db_sources", refresh)
    monkeypatch.setattr(tracker, "check_acceptance", check)
    monkeypatch.setattr(tracker, "run_connected", lambda run, **_kw: asyncio.run(run(None)))


def _reset_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    tracker.register_tracker_embed_reset(parser.add_subparsers(dest="command"))
    return parser.parse_args(["tracker-embed-reset", *argv])


class _Cursors:
    def __init__(self) -> None:
        self.cleared: list[tuple[str, str, str]] = []

    async def get(self, org: str, ns: str, kind: str) -> str:
        return "2026-01-01"

    async def clear(self, org: str, ns: str, kind: str) -> None:
        self.cleared.append((org, ns, kind))


def test_a_registry_only_deployment_resolves_its_org_once_connected(monkeypatch) -> None:
    """With self-service sources alone, the org comes from the registry the command read,
    and the cell is asked about that org before anything is cleared."""
    from server.tracker.app import embed_index

    _configure(monkeypatch, {})
    checked: list[tuple[str, ...]] = []
    _connected(monkeypatch, [_row("globex", "rec", "tracker-b")], checked)
    cursors = _Cursors()
    monkeypatch.setattr(embed_index, "cursor_state", lambda: cursors)
    args = _reset_args(["--namespace", "tracker-b", "--kind", "issue", "--apply"])
    assert args.func(args) == 0
    assert args.org == "globex" and checked == [("globex",)]
    assert cursors.cleared == [("globex", "tracker-b", "issue")]


@pytest.mark.parametrize("command", ["tracker-dupcheck-fit", "tracker-embed-reset"])
def test_an_operator_org_and_a_registry_org_need_org_before_any_work(
    monkeypatch, capsys, command: str
) -> None:
    """Operator entries in one org and a registry row in another name two orgs: the
    command exits 2 naming both, and neither reads a namespace nor clears a cursor."""
    from server.tracker.app import embed_index

    _configure(monkeypatch, _ACME)
    checked: list[tuple[str, ...]] = []
    _connected(monkeypatch, [_row("globex", "rec", "tracker-b")], checked)
    monkeypatch.setattr(
        "server.tracker.app.source.tracker_source",
        lambda *a: pytest.fail("read a namespace without an org"),
    )
    monkeypatch.setattr(
        embed_index, "cursor_state", lambda: pytest.fail("cleared a cursor without an org")
    )
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    tracker.register_tracker_dupcheck_fit(sub)
    tracker.register_tracker_embed_reset(sub)
    args = parser.parse_args([command, "--namespace", "tracker-b"])
    with pytest.raises(SystemExit) as stopped:
        args.func(args)
    assert stopped.value.code == 2 and checked == []
    assert "pass --org (one of: acme, globex)" in capsys.readouterr().err


def test_a_named_org_reads_no_registry(monkeypatch) -> None:
    from server.tracker.app import embed_index

    _configure(monkeypatch, {**_ACME, **_GLOBEX})
    checked: list[tuple[str, ...]] = []
    _connected(monkeypatch, [], checked)
    monkeypatch.setattr(
        registry_sources, "refresh_db_sources", lambda **_kw: pytest.fail("read the registry")
    )
    cursors = _Cursors()
    monkeypatch.setattr(embed_index, "cursor_state", lambda: cursors)
    args = _reset_args(["--namespace", "tracker-b", "--org", "globex", "--kind", "pr", "--apply"])
    assert args.func(args) == 0
    assert checked == [] and cursors.cleared == [("globex", "tracker-b", "pr")]


@pytest.mark.parametrize(
    ("flags", "said"),
    [
        (["--source", "rec-b", "--org", "acme"], "'rec-b' is not a tracker source of org 'acme'"),
        (
            ["--namespace", "tracker-b", "--org", "acme"],
            "namespace 'tracker-b' is not a tracker namespace of org 'acme'",
        ),
        (["--namespace", "tracker-b"], "pass --org"),
    ],
)
def test_the_contract_check_looks_up_a_source_or_namespace_in_its_org(
    monkeypatch, capsys, flags: list[str], said: str
) -> None:
    from server.tracker.store.source import qa_intel

    async def _close() -> None:
        return None

    _configure(monkeypatch, {**_ACME, **_GLOBEX})
    monkeypatch.setattr(qa_intel, "close", _close)
    parser = argparse.ArgumentParser()
    tracker.register_tracker_contract_check(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["tracker-contract-check", *flags])
    try:
        rc = args.func(args)
    except SystemExit as stopped:
        rc = stopped.code
    assert rc in (1, 2) and said in capsys.readouterr().err
