"""`loom evaluate memory` against a running server, and the calls its page sends by hand,
run as printed: `docs/guides/evaluate-team-memory.md`."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._resources import letters_id, unique_org

# Its clients declare no session protection: it needs a deployment without the mirror
# latch, and runs before any mirror is made (`_session_protection`).
pytestmark = pytest.mark.undeclared

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs/guides/evaluate-team-memory.md"
KEY = "payments/retry-policy"
_BLOCK = re.compile(r"^```bash\n(.*?)^```$", re.MULTILINE | re.DOTALL)


def _run(argv: list[str], url: str, token: str) -> str:
    """What `argv` prints on standard output; a non-zero exit fails."""
    env = {**os.environ, "LOOM_ENV_FILE": "", "LOOM_BASE_URL": url, "LOOM_API_KEY": token}
    ran = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=400)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    return ran.stdout


def test_every_step_passes_and_the_namespaces_are_removed(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("evaluate")
    token = mint_test_token(org=org, namespaces=["*"], roles=["admin"])
    command = [sys.executable, "-m", "server.cli", "evaluate", "memory", "--json"]
    out = json.loads(_run(command, control_plane_url, token))
    assert [(s["n"], s["status"]) for s in out["steps"]] == [
        (n, "pass") for n in (1, 2, 3, 4, 5, 6, 0)
    ]
    assert (out["passed"], out["failed"], out["removed"]) == (7, 0, True)
    # The listing of every namespace of an org is an org admin's.
    lister = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"])
    left = httpx.post(
        f"{control_plane_url}/v1/namespace.list",
        json={"org": org},
        headers={"Authorization": f"Bearer {lister}"},
        timeout=60,
    )
    assert (left.status_code, left.json().get("rows")) == (200, []), left.text


class _Page:
    """The page's shell blocks by section, sent to the server under test: its address, the
    org, the namespace and the folder take this run's values, each call carries a token as
    the page says to on a server with sign-in, and the container's `loom` is this one."""

    def __init__(self, url: str, org: str, token: str, bundle: Path) -> None:
        self._url, self._token = url, token
        self.namespace = f"by-hand-{letters_id()[:12]}"
        text = PAGE.read_text(encoding="utf-8")
        kind = "-H 'Content-Type: application/json'"
        for printed, sent in (
            ("http://localhost:7777", url),
            ('"org": "dev"', f'"org": "{org}"'),
            ("--org dev", f"--org {org}"),
            ("/tmp/evaluate-by-hand", str(bundle)),
            ("evaluate-by-hand", self.namespace),
            (kind, f'{kind} -H "Authorization: Bearer $LOOM_API_KEY"'),
            (
                'docker compose --project-directory "$HOME/.loom" exec loom loom',
                f"{sys.executable} -m server.cli",
            ),
        ):
            assert printed in text, f"the page prints no {printed}"
            text = text.replace(printed, sent)
        self._sections = dict(s.split("\n", 1) for s in text.split("\n## ")[1:])

    def block(self, heading: str, n: int = 0) -> str:
        return _BLOCK.findall(self._sections[heading])[n]

    def answers(self, block: str) -> list[Any]:
        """Each JSON document the block prints, in order."""
        printed = _run(["bash", "-euo", "pipefail", "-c", block], self._url, self._token).strip()
        documents = []
        while printed:
            document, end = json.JSONDecoder().raw_decode(printed)
            documents.append(document)
            printed = printed[end:].lstrip()
        return documents


def test_the_calls_of_the_page_prove_what_it_says(
    control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    if not shutil.which("jq") or not shutil.which("curl"):
        pytest.skip("the page's calls need curl and jq")
    org = unique_org("evaluate-page")
    token = mint_test_token(org=org, namespaces=["*"], roles=["admin"])
    page = _Page(control_plane_url, org, token, tmp_path / "bundle")
    was, now = (
        f"retry_delay() in src/retry.py waits {n} seconds between attempts." for n in (2, 5)
    )

    assert page.answers(page.block("What it does")) == [{"registered": True}]
    recorded = page.answers(page.block("1. Agent A records a pinned decision"))
    assert recorded == [{"status": "active", "pinned": True}]

    searched, opened = page.answers(page.block("2. Agent B finds it"))
    assert (searched["memory_key"], searched["agent"]) == (KEY, "agent-a")
    assert opened == {"memory_key": KEY, "agent": "agent-a"}

    updated, texts = page.answers(page.block("3. The decision changes"))
    assert updated == {"updated": True}
    assert "5 seconds" in texts[0] and "2 seconds" not in "".join(texts)

    before = "4. What did we believe before?"
    newer, older = page.answers(page.block(before))
    assert (newer["value"], older["value"]) == (now, was)
    asked = page.block(before, 1)
    assert "<written_at>" in asked
    [then] = page.answers(asked.replace("<written_at>", older["written_at"]))
    assert then["value"] == was and then["superseded_at"]

    [refused] = page.answers(page.block("5. Another agent cannot replace the pinned memory"))
    assert refused["code"] == "PINNED_CONFLICT"

    portable = "6. Export to Markdown and read it back"
    _run(["bash", "-euo", "pipefail", "-c", page.block(portable)], control_plane_url, token)
    assert page.answers(page.block(portable, 1)) == [
        {"value": now, "pinned": True, "files": ["src/retry.py"]}
    ]

    [unanswered] = page.answers(page.block("Control: a question no memory answers"))
    assert unanswered["abstain"] is True

    erased, deleted = page.answers(page.block("Remove what you made"))
    assert (erased, deleted) == ({"status": "completed"}, {"deleted": True})
