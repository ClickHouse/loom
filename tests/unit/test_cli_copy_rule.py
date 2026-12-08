"""`loom copy-rule run` (the Python SDK's command): a preview by default, a run with
`--apply --revision <n>`, and nothing sent when `--apply` names no revision."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from tests.unit.test_cli_curator import _wired

ANSWER: dict[str, Any] = {
    "rule_id": "runbooks",
    "revision": 3,
    "from_namespace": "alice-notes",
    "conditions_sha256": "ab" * 32,
    "matched": 3,
    "would_apply": 1,
    "noop": 1,
    "refused": 1,
    "already_copied": 0,
    "truncated": False,
    "reasons": {"pending": 1, "removed": 1},
    "rows": [
        {"memory_key": "runbook/deploy", "status": "would_apply", "reason": ""},
        {"memory_key": "runbook/pager", "status": "noop", "reason": "pending"},
        {"memory_key": "runbook/old\nline", "status": "refused", "reason": "removed"},
    ],
    "dry_run": True,
    "applied": 0,
    "failed": 0,
    "pending": 1,
}


class _Wire:
    """A server that answers every `memory.copy_rule.run` with one reply and keeps the
    bodies it was sent."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.bodies: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/memory.copy_rule.run"
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json=self.reply)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    argv = ["copy-rule", "run", "runbooks", "--namespace", "team", "--org", "acme", *args]
    code = cli.main(argv)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_apply_without_a_revision_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys, "--apply")
    assert (code, out) == (1, "")
    assert "--apply needs --revision" in err
    assert wire.bodies == []
    # With the revision the same command sends the run.
    code, _, err = _run(capsys, "--apply", "--revision", "3")
    assert (code, err) == (0, "")
    [body] = wire.bodies
    assert (body["rule_id"], body["dry_run"], body["revision"]) == ("runbooks", False, 3)
    assert (body["org"], body["namespace"]) == ("acme", "team")


def test_the_default_is_a_preview_that_prints_the_counts_and_the_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = _wired(monkeypatch, tmp_path, _Wire(ANSWER))
    code, out, err = _run(capsys)
    assert (code, err) == (0, "")
    [body] = wire.bodies
    assert body["dry_run"] is True and "revision" not in body
    assert out.split("\n") == [
        "copy rule runbooks revision 3, from alice-notes: preview, 3 matched",
        "would_apply 1, applied 0, failed 0, noop 1, refused 1, already_copied 0; "
        "1 undecided before this call",
        "reasons: pending 1, removed 1",
        "  would_apply: runbook/deploy",
        "  noop (pending): runbook/pager",
        # A key is its writer's text: a line break in it stays on the row's line.
        "  refused (removed): runbook/old\\nline",
        "dry run: nothing was sent; re-run with --apply to send it, with --revision 3",
        "",
    ]
