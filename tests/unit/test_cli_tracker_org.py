"""The `loom tracker-*` commands act in one org: the one `--org` names, else the one org
the tracker configuration names. A configuration of several orgs, or of none, needs
`--org`, and a source or namespace is looked up in that org alone."""

from __future__ import annotations

import argparse
import json
from typing import Any

import pytest

import server.tracker.domain.sources as qs
from server.cli import tracker
from server.settings import settings

ENDPOINT = {"host": "db.example.com", "database": "record"}


def _configure(monkeypatch: pytest.MonkeyPatch, namespaces: dict[str, Any]) -> None:
    sources = {"rec-a": ENDPOINT, "rec-b": ENDPOINT}
    monkeypatch.setattr(
        settings, "tracker_sources_json", json.dumps({"sources": sources, "namespaces": namespaces})
    )
    monkeypatch.setattr(settings, "tracker_self_service_enabled", False)
    qs.reset_warnings_for_tests()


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


@pytest.mark.parametrize("command", ["tracker-dupcheck-fit", "tracker-embed-reset"])
def test_a_namespace_command_stops_before_any_work_without_its_org(
    monkeypatch, capsys, command: str
) -> None:
    _configure(monkeypatch, {**_ACME, **_GLOBEX})
    monkeypatch.setattr(
        tracker, "run_connected", lambda *a, **k: pytest.fail("connected without an org")
    )
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    tracker.register_tracker_dupcheck_fit(sub)
    tracker.register_tracker_embed_reset(sub)
    args = parser.parse_args([command, "--namespace", "tracker-a"])
    assert args.org == ""
    with pytest.raises(SystemExit) as stopped:
        args.func(args)
    assert stopped.value.code == 2 and "pass --org" in capsys.readouterr().err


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
