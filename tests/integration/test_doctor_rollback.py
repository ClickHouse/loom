"""`loom doctor --rollback-to` against a real ClickHouse: every statement it sends runs, a
bot writer seen within the quiet period fails the rollback below the label releases, one
seen only before it is named in a warning, a registered writer bot is listed with the
commands that pause and restore it and stays registered, below the reader release a
shadow row fails it, and below the labelled blocks release a working-memory block stored in
a shadow fails it. The deployment's ClickHouse holds other tests' rows too, so each
case seeds what makes its line fail or warn and asserts no more than that: never the
command's exit code, which another test's rows decide too. Skips without LOOM_CH_HOST,
and under the Postgres authority, whose bot registry the seed does not reach.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.cli import doctor_rollback
from server.cli.doctor import FAIL, PASS, WARN
from server.core import instances, naming, pg
from server.core.label_scope import (
    LABEL_READER_MIGRATION,
    LABELLED_BLOCKS_MIGRATION,
    WRITE_LABELS_MIGRATION,
)
from tests.integration._resources import ch_client_from_env, unique_org


@pytest.fixture
def ch() -> Iterator[Any]:
    if pg.enabled():
        pytest.skip("the registered bots are Postgres's under its authority")
    client = ch_client_from_env()
    yield client
    client.close()


def _lines(target: int, **kw: Any) -> dict[str, tuple[str, str]]:
    return {
        name: (status, text) for name, status, text in doctor_rollback.rollback_checks(target, **kw)
    }


def test_every_statement_runs_and_names_its_line(ch: Any) -> None:
    """Fails when a statement the check sends is refused by ClickHouse: its line reads
    'could not read' instead of judging."""
    lines = _lines(LABEL_READER_MIGRATION - 1)
    assert set(lines) >= {
        "rollback_target",
        "rollback_bot_writers",
        "rollback_registered_writers",
        "rollback_label_state",
        "rollback_labelled_blocks",
    }
    assert lines["rollback_target"][0] == PASS
    assert not [n for n, (_s, text) in lines.items() if "could not read" in text], lines


def test_a_rollback_at_or_above_the_labelled_blocks_release_skips_its_checks(
    ch: Any,
) -> None:
    # What later releases check is asked of any target below them.
    at_blocks = set(_lines(LABELLED_BLOCKS_MIGRATION))
    assert "rollback_target" in at_blocks
    assert not at_blocks & {
        "rollback_bot_writers",
        "rollback_registered_writers",
        "rollback_label_state",
        "rollback_labelled_blocks",
    }
    assert set(_lines(WRITE_LABELS_MIGRATION)) == at_blocks | {"rollback_labelled_blocks"}
    above = _lines(instances.schema_version() + 1)
    assert above["rollback_target"][0] == FAIL


def _bot_wrote(ch: Any, org: str, writer: str, *, ago_s: int = 0) -> None:
    """A ledger row of a labelled write by `writer` under the bot rule, `ago_s` seconds
    ago."""
    ch.insert(
        "loom.agent_events",
        [
            [
                datetime.now(UTC) - timedelta(seconds=ago_s),
                org,
                "c",
                "bot",
                "-",
                "-",
                "memory.set",
                f"{org}-r1",
                5,
                True,
                writer,
                {"writer_rule": "bot"},
            ]
        ],
        column_names=[
            "ts",
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "operation",
            "request_id",
            "latency_ms",
            "success",
            "subject",
            "args",
        ],
    )


def _register_bot(ch: Any, org: str, name: str) -> None:
    """An active registered bot that holds writer on `c`."""
    ch.insert(
        "loom.machine_identities",
        [[name, org, [("c", "writer")], "", "", "", {}, 1, "test", 1]],
        column_names=[
            "name",
            "org",
            "ns_roles",
            "public_keys",
            "issuer",
            "audience",
            "claims",
            "active",
            "updated_by",
            "version",
        ],
    )


def test_a_recent_bot_writer_fails_the_rollback(ch: Any) -> None:
    org = unique_org("rollback")
    writer = f"sa:{org}-writer"
    _bot_wrote(ch, org, writer)
    status, text = _lines(WRITE_LABELS_MIGRATION - 1)["rollback_bot_writers"]
    assert status == FAIL
    assert writer in text or "more" in text


def test_a_registered_writer_bot_is_listed(ch: Any) -> None:
    org = unique_org("rollback")
    _register_bot(ch, org, f"{org}-bot")
    status, text = _lines(WRITE_LABELS_MIGRATION - 1)["rollback_registered_writers"]
    assert status == WARN
    assert f"--org {org}" in text or "more" in text


def test_a_bot_quiet_past_the_quiet_period_is_warned_of_and_stays_registered(ch: Any) -> None:
    """A registered bot whose last labelled write is older than `--quiet-s` does not fail
    the rollback between the two releases: the warnings name it, to keep its jobs stopped
    and with the commands that pause it, and the check leaves it registered and active, so
    the tokens its jobs hold keep working."""
    org = unique_org("rollback")
    name = f"{org}-x"
    writer = f"sa:{name}"
    _register_bot(ch, org, name)
    _bot_wrote(ch, org, writer, ago_s=300)
    lines = _lines(WRITE_LABELS_MIGRATION - 1, quiet_s=60, window_s=3600)
    assert writer not in lines["rollback_bot_writers"][1]
    status, text = lines["rollback_recent_writers"]
    assert status == WARN and (writer in text or "more" in text)
    status, text = lines["rollback_registered_writers"]
    assert status == WARN and (f"--name {name}" in text or "more" in text)
    held = ch.query(
        "SELECT active FROM loom.machine_identities FINAL "
        "WHERE org = {org:String} AND name = {name:String}",
        parameters={"org": org, "name": name},
    ).result_rows
    assert held == [(1,)]


def test_a_shadow_row_fails_a_rollback_below_the_reader_release(ch: Any) -> None:
    org = unique_org("rollback")
    ch.insert(
        "loom.memory",
        [[org, naming.shadow_of("c"), "bot", "-", "-", "k", '"v"']],
        column_names=["org", "namespace", "agent", "user_id", "session_id", "memory_key", "value"],
    )
    status, text = _lines(LABEL_READER_MIGRATION - 1)["rollback_label_state"]
    assert status == FAIL and "shadow row(s)" in text
    assert "rollback_label_state" not in _lines(LABEL_READER_MIGRATION)


def test_a_working_memory_block_in_a_shadow_fails_a_rollback_below_its_release(ch: Any) -> None:
    org = unique_org("rollback")
    ch.insert(
        "loom.working_memory",
        [[org, naming.shadow_of("c"), "bot", "-", "-", "-", "notes", "v", 1]],
        column_names=[
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "run_id",
            "block_key",
            "content",
            "version",
        ],
    )
    status, text = _lines(WRITE_LABELS_MIGRATION)["rollback_labelled_blocks"]
    assert status == FAIL and (f"{org}/c/bot/-/-/-/notes" in text or "more" in text)
