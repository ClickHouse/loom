"""A coding plugin's session against a server holding a mirrored copy, played by
`integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs` (scenario `per-item`)
under a person's sign-in token, with `automatic_per_item` set to `true`.

Every content read the hooks make on their own names `include_per_item: true` with the
header `X-Loom-Read: automatic`, and the server takes it. The agent then reads the
namespace that holds the copy with `loom_search`, whose answer the server marks
`mirrored: true`. From that call's PostToolUse on, the hooks send nothing but the run's
mark, and the next prompt says that Loom keeps nothing from the session. The same session
whose search reads a namespace with no mirrored source goes on sending.

No hook's own read asks for documents (their packs name no `include_knowledge`), so this
server serves no automatic read a mirrored copy: the flag that a hook's own read sets is
covered by the plugin's unit tests (`tests/automatic-reads.test.mjs`).

Runs against a real control plane and ClickHouse (LOOM_BASE_URL, LOOM_CH_*) that require
sign-in, with node and git on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration import _in_process, _mirrored_copy
from tests.integration._resources import auth_on_sync, ch_target, past_rate_limit_sync, unique_org

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs"
# The hooks' namespace, and the one that holds the copy, which only the agent's search reads.
NOTES, ARCHIVE = "notes", "archive"
MCP_PATH = "/mcp?toolset=coding&schema_profile=plugin"
# What a flagged session says (`PROTECTED_LINE` in lib/session-protection.mjs).
PROTECTED_LINE = (
    "Loom keeps nothing from this session automatically. "
    "Ask the agent to save a note or decision to your own memories."
)
# The keys of the turn mark a flagged session may send (`offAllows` in lib/off-record-gate.mjs).
PROGRESS_KEYS = {"org", "namespace", "session_id", "run_id", "turn_open", "waiting", "signal_seq"}


def _search(c: httpx.Client, token: str, query: str, namespace: str) -> dict[str, Any]:
    """The MCP result of `loom_search` for `query` in `namespace`, on a connection of its
    own, as the plugin's MCP entry asks it."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}

    def rpc(method: str, params: dict[str, Any], session: str = "") -> httpx.Response:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        sent = {**headers, **({"Mcp-Session-Id": session} if session else {})}
        r = past_rate_limit_sync(lambda: c.post(MCP_PATH, json=body, headers=sent))
        assert r.status_code == 200, r.text[:400]
        return r

    hello = {"protocolVersion": "2025-11-25", "capabilities": {}}
    opened = rpc("initialize", {**hello, "clientInfo": {"name": "claude-code", "version": "1"}})
    arguments = {"query": query, "namespaces": [namespace]}
    answer: dict[str, Any] = rpc(
        "tools/call",
        {"name": "loom_search", "arguments": arguments},
        opened.headers["mcp-session-id"],
    ).json()
    assert answer["result"].get("isError") is not True, answer
    result: dict[str, Any] = answer["result"]
    return result


@pytest.fixture(scope="module")
def world(control_plane_url: str) -> dict[str, Any]:
    """An org whose person holds `notes` and `archive`, a mirrored copy in `archive` whose
    list names the person, the person's sign-in token, and the MCP results of the person's
    `loom_search` of each namespace for the copy's text."""
    from server.auth.jwt import mint_token
    from server.knowledge.domain.access_list import AccessList

    if not shutil.which("node") or not shutil.which("git"):
        pytest.skip("the plugin session needs node and git on PATH")
    ch_target()  # skips without LOOM_CH_HOST
    if not auth_on_sync(control_plane_url):
        pytest.skip("only a signed-in caller reads a mirrored copy (LOOM_AUTH_REQUIRED=true)")
    org, person = unique_org("plugin-per-item"), f"lee-{uuid.uuid4().hex[:6]}"
    text = f"the archive note {uuid.uuid4().hex} names the east door of the vault"
    copy = AccessList(owner=person)
    _in_process.run(lambda: _mirrored_copy.install(org, ARCHIVE, text, copy, embed=text))
    token = mint_token(
        person,
        org,
        [NOTES, ARCHIVE],
        ["writer"],
        ttl_seconds=900,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    with httpx.Client(base_url=control_plane_url, timeout=60, trust_env=False) as c:
        searches = {ns: _search(c, token, text, ns) for ns in (ARCHIVE, NOTES)}
    return {"url": control_plane_url, "org": org, "token": token, "searches": searches}


def _session(world: dict[str, Any], plugin: str, searched: str, tmp: Path) -> dict[str, Any]:
    """The `per-item` session of `plugin` under `automatic_per_item: true`, its hooks
    writing to `notes` and its agent's search the one of `searched`; its report."""
    node = shutil.which("node")
    assert node
    result, report = tmp / "search.json", tmp / "report.json"
    result.write_text(json.dumps(world["searches"][searched]))
    env = {"PATH": os.environ["PATH"], "LOOM_API_KEY": world["token"]}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ["--plugin", plugin, "--server", world["url"], "--org", world["org"]]
    args += ["--namespace", NOTES, "--scenario", "per-item", "--peritem", "true"]
    args += ["--toolresult", str(result), "--report", str(report)]
    done = subprocess.run(
        [node, str(DRIVER), *args], env=env, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-4000:]
    out: dict[str, Any] = json.loads(report.read_text())
    return out


def _op(request: dict[str, Any]) -> str:
    """The op a request the recorder logged calls; '' for a path that names none."""
    path = str(request["path"]).split("?")[0]
    return path.removeprefix("/v1/") if path.startswith("/v1/") else ""


def _is_mark(request: dict[str, Any]) -> bool:
    """Whether `request` is the run's mark a flagged session may send: a begin or a close
    marked off the record, or a turn's progress that carries nothing else."""
    op, body = _op(request), json.loads(request["body"] or "{}")
    if op == "run.progress":
        return set(body) <= PROGRESS_KEYS
    return (
        op in {"run.begin", "run.complete"} and body.get("metadata", {}).get("off_record") is True
    )


def _said(printed: list[dict[str, str]]) -> int:
    """How many of a prompt's hooks printed the session rule's line."""
    return sum(PROTECTED_LINE in hook["stdout"] for hook in printed)


@pytest.mark.parametrize("plugin", ["claude-code", "codex"])
def test_a_search_that_served_a_mirrored_copy_leaves_only_the_runs_mark_to_send(
    world: dict[str, Any], plugin: str, tmp_path: Path
) -> None:
    """Fails when a content read the hooks make on their own names another
    `include_per_item` than the setting or no `X-Loom-Read` mark, when the server refuses
    one, when a request after the search's PostToolUse is anything but the run's mark, or
    when the next prompt does not say that Loom keeps nothing from the session."""
    from server.core.per_item_scope import CensusClass
    from server.operations.content import CENSUS

    search = world["searches"][ARCHIVE]
    assert search["structuredContent"]["mirrored"] is True, search
    session = _session(world, plugin, ARCHIVE, tmp_path)
    requests, read_at = session["requests"], session["read_at"]
    reads = [r for r in requests[:read_at] if _op(r) in CENSUS]
    assert "context.pack" in {_op(r) for r in reads}, [_op(r) for r in requests[:read_at]]
    for r in reads:
        sent = json.loads(r["body"] or "{}")
        named = sent.get("include_per_item", "absent")
        rendered = CENSUS[_op(r)] is CensusClass.RENDERED
        assert named == ("absent" if rendered else True), f"{_op(r)}: {named}"
        assert r["read"] == "automatic", _op(r)
        status = r.get("status", 0)
        assert status < 500 and status != 422, f"{_op(r)}: {status} {r.get('answer')}"
    assert all(r.get("status") == 200 for r in reads if _op(r) == "context.pack"), reads
    for r in requests[read_at:]:
        assert not _op(r) or _is_mark(r), f"{_op(r)} sent after the read: {r['body'][:300]}"
    first, second = session["prompts"]
    assert (_said(first), bool(_said(second))) == (0, True), second


def test_a_search_of_no_mirrored_source_leaves_the_session_sending(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when a Loom tool's answer that served no mirrored copy flags the session: the
    hooks send only the run's mark after it, or a prompt says that Loom keeps nothing."""
    search = world["searches"][NOTES]
    assert search.get("structuredContent", {}).get("mirrored") is not True, search
    session = _session(world, "claude-code", NOTES, tmp_path)
    after = [r for r in session["requests"][session["read_at"] :] if _op(r)]
    assert [r for r in after if not _is_mark(r)], [_op(r) for r in after]
    assert [_said(printed) for printed in session["prompts"]] == [0, 0]
