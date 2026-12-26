"""`loom knowledge source` run as its parser dispatches it, with every op call answered
alike, for the tests of its commands and of the journeys that use them."""

from __future__ import annotations

import argparse
from typing import Any

import pytest

from server.cli import knowledge_source as cli


def run_source(argv: list[str]) -> int:
    """The exit status of `loom knowledge source <argv>`, as the parser dispatches it."""
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    args = parser.parse_args(["source", *argv, "--server-url", "http://x", "--token", "t"])
    return int(args.func(args))


def answer_every_call(
    monkeypatch: pytest.MonkeyPatch, status: int, answer: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every call answers `answer`; what each sent is returned."""
    sent: list[dict[str, Any]] = []

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
        sent.append({"op": op, **body})
        return status, answer

    monkeypatch.setattr(cli, "connect", lambda args: ("tok", "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", post_op)
    return sent
