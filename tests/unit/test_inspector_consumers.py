"""The command line's inspection commands are an inspector, as the dashboard and the
assistant are.

`loom skill show` and `loom skill diff` name the consumer `loom-cli-inspect`. A report
that leaves inspectors out of what it counts as use reads `INSPECTOR_CONSUMERS`, so
these tests fail when the command line's consumer is not a member, when the SDK's
constant is not the server's, when the namespace audit's summary counts such a read as
use, or when a token's own `consumer` claim is replaced by the field. The summary's
sentence is checked in `test_namespace_audit.py`.

`skill.usage` answers an inspector's read under who fetched, told apart by `consumer`
alone, and `loom skill usage` and the dashboard's Fetches tab word such a read as a
look. Each keeps its own copy of the inspectors' names, so a test fails when a copy is
not the server's.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from loom import cli_skill, cli_skill_usage

from server.core.paths import REPO_ROOT
from server.identity.api.models_namespace_catalog import NamespaceAuditInput
from server.identity.app import namespace_audit as na
from server.observability import consumer
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.principals import principal


def test_the_command_line_inspector_is_the_third_inspector() -> None:
    assert consumer.CLI_INSPECT_CONSUMER == cli_skill.INSPECT_CONSUMER == "loom-cli-inspect"
    assert consumer.INSPECTOR_CONSUMERS == ("loom-ui", "loom-assistant", "loom-cli-inspect")
    assert len(consumer.CLI_INSPECT_CONSUMER) <= consumer.CONSUMER_MAX_CHARS


def _dashboard_inspectors() -> set[str]:
    """The consumers the Fetches tab words as a look, read from its source: the
    members of its `INSPECTOR_CONSUMERS` set, a name resolved to the constant `api.ts`
    exports."""
    src = REPO_ROOT / "frontend/src"
    page = (src / "views/skills/FetchesTab.tsx").read_text(encoding="utf-8")
    listed = re.search(r"const INSPECTOR_CONSUMERS[^=]*= new Set\(\[(.*?)\]\);", page, re.S)
    assert listed, "FetchesTab.tsx declares no INSPECTOR_CONSUMERS set"
    api = (src / "api.ts").read_text(encoding="utf-8")
    names = set()
    for member in (m.strip() for m in listed.group(1).split(",") if m.strip()):
        found = re.fullmatch(r'"([^"]+)"', member) or re.search(
            rf'^export const {re.escape(member)} = "([^"]+)";$', api, re.M
        )
        assert found, f"{member} is neither a string nor a constant of api.ts"
        names.add(found.group(1))
    return names


def test_the_command_words_the_servers_inspectors_as_looks() -> None:
    """Fails when the consumers `loom skill usage` words as a look are not the server's
    inspectors: a name the copy lacks prints a look as a fetch, and a name only the
    copy holds prints a fetch as a look."""
    assert cli_skill_usage.INSPECTOR_CONSUMERS == frozenset(consumer.INSPECTOR_CONSUMERS)


def test_the_dashboard_words_the_servers_inspectors_as_looks() -> None:
    """Fails when the consumers the Fetches tab words as a look are not the server's
    inspectors, for the same two reasons."""
    assert _dashboard_inspectors() == set(consumer.INSPECTOR_CONSUMERS)


def test_a_tokens_consumer_claim_outranks_the_field() -> None:
    """A token minted with a bound `consumer` keeps that name whatever the request
    sends, so the looks of such a token stay counted."""
    sent = {"consumer": consumer.CLI_INSPECT_CONSUMER}
    bound = principal("viewer", consumer="deploy-bot")
    assert consumer.resolve_consumer_and_source(sent, bound) == (
        "deploy-bot",
        consumer.SOURCE_CLAIMED,
    )
    assert consumer.resolve_consumer_and_source(sent, principal("viewer")) == (
        consumer.CLI_INSPECT_CONSUMER,
        consumer.SOURCE_SELF_REPORTED,
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_inspector_consumers() -> None:
    """Fails when the namespace audit's summary counts a read by the command line's
    inspection commands as use of the namespace."""

    def call(operation: str, named: str) -> str:
        return (
            "INSERT INTO loom.agent_events (org, namespace, agent, operation, consumer, ts) "
            f"VALUES ('o', 'ns', 'bot', '{operation}', '{named}', now())"
        )

    rows = [
        call("memory.get", ""),
        call("memory.get", consumer.CLI_INSPECT_CONSUMER),
        call("memory.search", consumer.CLI_INSPECT_CONSUMER),
        # A name close to the inspector's is another consumer, and counts.
        call("memory.search", "loom-cli"),
    ]

    class _Local:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            # The ledger summary also reads which keys are procedures (loom.memory).
            return run(
                [
                    "SET enable_quantized_codec = 1",
                    ddl("memory"),
                    ddl("agent_events"),
                    ddl("agent_events_private"),
                    *rows,
                ],
                sql,
                params,
            )

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            found = await self.query_all(sql, params)
            return found[0] if found else None

    audit = await na.new_audit(NamespaceAuditInput(org="o", namespace="ns"), ch=_Local())
    await audit.summary_ledger()
    s = audit.summary
    assert (s.gets, s.searches, s.inspector_calls, s.ledger_calls) == (1, 1, 2, 2)
