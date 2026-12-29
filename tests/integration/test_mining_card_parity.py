"""The source card and `loom knowledge source inspect` read one mining view, against a
running server: the `mining` of `knowledge.source.inspect`, which the card reads, is the
`mining` the CLI's `inspect --json` prints, and the CLI's own inspect prints that view's
lines. `loom knowledge source assign --mining` makes a source that mines whatever its
origin's default, set by an admin.

A defect these fail on: a view the CLI and the card build apart, a line the CLI drops, or a
sent switch the default overrides.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

import httpx
import pytest

from server.cli import knowledge_source as cli
from server.cli.knowledge_source_inspect import mining_lines
from tests.integration._resources import seed_namespaces, unique_org

WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


def _run(base: str, token: str, org: str, argv: list[str]) -> int:
    """The exit status of `loom knowledge source <argv>` against the server at `base`."""
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    args = parser.parse_args(
        ["source", *argv, "--server-url", base, "--token", token, "--org", org]
    )
    return int(args.func(args))


def test_the_card_s_read_and_inspect_print_one_mining_view(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    org = worker_source_org(unique_org("mining-parity"))
    # The agent's home as its first exchange leaves it: the directory row and its grant.
    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": HOME, "owner_email": WORKER, "tags": ["machine:fleet"]}],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    assign = [
        "assign",
        "--namespace",
        HOME,
        "--name",
        "notes",
        "--worker-subject",
        WORKER,
        "--reader",
        "pages",
        "--ref",
        "notes-1",
        "--generation",
        "1",
        "--profile-digest",
        DIGEST,
        "--selection",
        "selected",
        "--item",
        "page-1",
        "--mining",
    ]
    assert _run(control_plane_url, host, org, assign) == 0, capsys.readouterr().err
    capsys.readouterr()

    named = {"org": org, "namespace": HOME, "name": "notes"}

    def card() -> dict[str, Any]:
        r = _post(control_plane_url, host, "knowledge.source.inspect", named)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json()["mining"])

    def printed(*flags: str) -> str:
        argv = ["inspect", "--namespace", HOME, "--name", "notes", *flags]
        assert _run(control_plane_url, host, org, argv) == 0
        return capsys.readouterr().out

    # The worker may finish finding the source's documents between two reads: compare a
    # CLI read with card reads on both sides of it that agree.
    for _ in range(5):
        before = card()
        shown = json.loads(printed("--json"))["mining"]
        if card() == before:
            break
    else:
        pytest.fail("the source's mining view kept changing between reads")
    assert shown == before
    assert (before["mine_decisions"], before["default_reason"]) == (True, "set_by_admin")
    assert "not_mined" not in before

    for _ in range(5):
        before = card()
        text = printed()
        if card() == before:
            break
    else:
        pytest.fail("the source's mining view kept changing between reads")
    for line in mining_lines(before):
        assert line in text.splitlines(), line
