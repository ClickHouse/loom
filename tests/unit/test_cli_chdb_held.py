"""A `loom` command run while another process holds the chDB data directory (`loom lite`
running on it) ends with chDB's refusal on one line, whichever way it connects.

The engine opens the directory at a connection's first statement, and the connect's probes
only log a failure there, so the first statement to raise is the pairing check of
`connect_verified`. It exits as for a ClickHouse that does not answer
(`ClickHouseUnreachable`): one line and status 1, or the exit a command picks for that.
Every command but `loom doctor` passes it before its work, `loom code` and `loom
tracker-feed` before their own `connect_declared`. The doctor's checks connect with
`connect_declared` alone and make each failure a line of the report, which an exit from
that connect would end instead."""

from __future__ import annotations

import argparse
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import clickhouse_connect
import pytest

from server.cli._ch import ClickHouseUnreachable
from server.core import background, chdb
from server.core import ch as core_ch
from server.settings import settings


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """LOOM_STORAGE=chdb on a directory whose engine refuses the open with the code a held
    one gives (76), behind a fresh client: the reason Loom gives."""

    def refuse(**_: object) -> Any:
        raise RuntimeError("Code: 76. DB::Exception: Cannot lock file /x/status")

    client = core_ch.CHClient()
    monkeypatch.setitem(sys.modules, "chdb", types.ModuleType("chdb"))
    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(settings, "chdb_path", str(tmp_path / "lite"))
    monkeypatch.setattr(clickhouse_connect, "get_client", refuse)
    monkeypatch.setattr(core_ch, "get_client", lambda: client)
    monkeypatch.setattr(background, "_buffer_drainers", {})
    return f"another process (such as Loom Lite) has {chdb.data_path()} open"


def _sql_access_grant(_tmp: Path) -> int:
    from server.cli import sql_access

    args = argparse.Namespace(
        user="acme_bi", org="o", namespaces="a", all=False, rotate=False, views=None
    )
    return sql_access._cmd_grant(args)


def _governance_journal_export(tmp: Path) -> int:
    from server.cli import governance_journal

    return governance_journal._cmd_export(argparse.Namespace(out=str(tmp / "journal")))


def _provider_lock_clear(_tmp: Path) -> int:
    from server.cli import provider_lock

    return provider_lock._cmd_clear(argparse.Namespace(holder="h"))


def _tracker_feed_init(_tmp: Path) -> int:
    from server.cli import tracker_feed

    return tracker_feed._command(argparse.Namespace(feed_command="init", org="team"))


@pytest.mark.parametrize(
    "command",
    [
        # `_connected`: connect_verified, then the participant's admission
        _sql_access_grant,
        # `run_connected`
        _governance_journal_export,
        # `run_control_connected`
        _provider_lock_clear,
        # connect_verified, then `connect_external` (`connect_checked`) for the record database
        _tracker_feed_init,
    ],
    ids=["sql-access grant", "governance-journal export", "provider-lock clear", "tracker-feed"],
)
def test_a_command_exits_with_chdbs_refusal_on_one_line(
    command: Callable[[Path], Any], held: str, tmp_path: Path
) -> None:
    """A SystemExit whose code is text: the interpreter prints it and exits 1."""
    with pytest.raises(ClickHouseUnreachable) as exited:
        command(tmp_path)
    assert exited.value.code == f"  ✗ could not start chDB: {held}"


def test_a_code_command_returns_its_own_exit_for_a_store_it_cannot_open(
    held: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`loom code ship` connects with `connect_code_plane` inside the runner's
    `connect_verified`, which refuses first: it returns the exit it names for a store that
    does not answer (75, retry later) with the reason on one line."""
    from server.cli import code_run, code_ship

    monkeypatch.setattr(code_run, "_setup_cli_logging", lambda: None)
    assert code_ship._cmd_ship(argparse.Namespace()) == code_ship.RETRY
    assert capsys.readouterr().err.splitlines() == [
        f"loom code ship: ✗ could not start chDB: {held}"
    ]


def test_a_doctor_check_reports_the_refusal_on_its_line(held: str) -> None:
    """The doctor goes on past a check whose store cannot be opened: its connect, which is
    not `connect_verified`, raises the refusal at the pairing check (`check_authority`),
    and the check makes it its line."""
    from server.cli import doctor

    assert doctor._doctor_settings_notices_check() == (
        "settings_notices",
        doctor.WARN,
        f"not checked: ChdbUnavailable: {held}",
    )
