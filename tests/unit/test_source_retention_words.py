"""A source's retention as the dashboard words it: its copy of the kinds that take
retention and of the server's bound equals the server's, and its no-retention label says
what the SDK's `loom sources show` prints. The dashboard's literals are read from
`frontend/src/lib/knowledgeSources.ts`."""

from __future__ import annotations

import re
from pathlib import Path

from loom import cli_sources

from server.knowledge.domain import source_controls

TS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "knowledgeSources.ts"


def _ts_record(name: str) -> dict[str, str]:
    """A `export const NAME: Record<string, string> = {...};` literal of the TS file."""
    text = TS.read_text()
    body = re.search(rf"export const {name}: Record<string, string> = \{{(.*?)\}};", text, re.S)
    assert body, name
    return dict(re.findall(r'^\s*(\w+): "([^"]*)",$', body.group(1), re.M))


def _ts_list(name: str) -> set[str]:
    text = TS.read_text()
    body = re.search(rf"export const {name}: readonly string\[\] = \[(.*?)\];", text, re.S)
    assert body, name
    return set(re.findall(r'"([^"]+)"', body.group(1)))


def test_the_dashboard_offers_retention_on_the_kinds_the_server_applies_it_to() -> None:
    """Fails when the dashboard lets a kind's switch on that the server refuses
    (`kind_not_ready`), or keeps one off that it applies."""
    assert _ts_list("RETENTION_KINDS") == set(source_controls.RETENTION_KINDS)


def test_the_dashboard_bounds_the_days_as_the_server_does() -> None:
    text = TS.read_text()
    bound = re.search(r"export const MAX_RETENTION_DAYS = (\d+);", text)
    assert bound and int(bound.group(1)) == source_controls.MAX_RETENTION_DAYS


def test_the_dashboard_and_the_sdk_say_what_keeps_a_source_with_no_retention() -> None:
    kept = _ts_record("KEPT_WHILE")
    assert kept == dict(cli_sources.KEPT_WHILE)
    # Every kind that takes retention has its words, and Slack's too.
    assert set(source_controls.RETENTION_KINDS) | {"slack"} <= set(kept)
