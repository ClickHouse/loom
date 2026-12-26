"""A coding plugin's sessions against a server holding a mirrored copy and a memory kept in
the person's own scope, played by `integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs`
(scenario `per-item`) under a person's sign-in token.

The person reads the copy with `loom_search`, so the memory they then write into `notes`,
whose second reader the copy's list leaves out, is kept in their own scope: the kept row.
At each `automatic_per_item` value (`own`, `false`, `true`) every content read the hooks
make on their own names it as `include_per_item`, with the header `X-Loom-Read: automatic`,
and the server takes it: the session primer's and the prompt recall's packs serve the kept
row at `own` and `true`, and not at `false`. The agent's own `loom_search` of the copy,
whose answer the server marks `mirrored: true`, flags the session: from that call's
PostToolUse on, the hooks send nothing but the run's mark, and the next prompt says that
Loom keeps nothing from the session. So do the sessions that descend from it (a subagent,
the session resumed, a `claude -p` started from its shell and a fork), and the fork's run
begins naming the session's run as `parent_run`. The same sessions after a search of a
namespace with no mirrored source go on sending.

A `loom: save` of another session (`tests/e2e/save-session.mjs`) is a write drawn from the
same reads. Its case holds the server to keeping every memory the save extracts in the
person's own scope, naming `withheld.kept_in` on each written row, and the save's report to
counting them by key: those the list of what it kept returned and those it left out, at
`own` and at `false`. The server stores the extraction write of `memory.set_from_messages`
unlabelled, with no `withheld.kept_in`, so that case fails until that write is labelled. A
`loom: save "<sentence>"` says so after its key, and the save report names the rows of a
bulk write the server kept from the write's answer. The plugin reads the MCP endpoint's
`include_per_item` as the server reads it, and its SessionStart primer speaks only when that
differs from the setting (`tests/e2e/per-item-readings.mjs` gives the plugin's readings).

No hook's own read asks for documents (their packs name no `include_knowledge`), so this
server serves no automatic read a mirrored copy: the flag that a hook's own read sets is
covered by the plugin's unit tests (`tests/automatic-reads.test.mjs`).

Runs against a real control plane and ClickHouse (LOOM_BASE_URL, LOOM_CH_*) that require
sign-in, with node and git on PATH.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration import _in_process, _mirrored_copy
from tests.integration._resources import (
    auth_on_sync,
    ch_target,
    grant_row,
    grant_rows,
    past_rate_limit_sync,
    unique_org,
)

ROOT = Path(__file__).resolve().parents[2]
E2E = ROOT / "integrations/claude-code-plugin/tests/e2e"
DRIVER = E2E / "run-ledger-session.mjs"
SAVE_DRIVER = E2E / "save-session.mjs"
READINGS = E2E / "per-item-readings.mjs"
# The hooks' namespace, and the one that holds the copy, which only the agent's search reads.
NOTES, ARCHIVE = "notes", "archive"
MCP_PATH = "/mcp?toolset=coding&schema_profile=plugin"
# What each `automatic_per_item` value sends as `include_per_item`.
SENT: dict[str, Any] = {"own": "own", "false": False, "true": True}
# What a flagged session says (`PROTECTED_LINE` in lib/session-protection.mjs).
PROTECTED_LINE = (
    "Loom keeps nothing from this session automatically. "
    "Ask the agent to save a note or decision to your own memories."
)
# The keys of the turn mark a flagged session may send (`offAllows` in lib/off-record-gate.mjs).
PROGRESS_KEYS = {"org", "namespace", "session_id", "run_id", "turn_open", "waiting", "signal_seq"}
# What a save report or a verbatim save's answer says of a memory kept in the person's own
# scope (`asideOfKept` and `asideLine` in lib/save-report.mjs).
KEPT_ASIDE = re.compile(
    r"in your own memories only: (?:it|they) drew on content not every reader here may see\."
)
# The `include_per_item` spellings an MCP endpoint may carry, as its URL holds them: none,
# the values, a word in another case, one Python's strip trims and JavaScript's does not,
# one JavaScript's trim drops and Python's keeps, and one neither reads.
SPELLINGS = (None, "own", "FALSE", "on", "%1Ctrue", "%EF%BB%BFfalse", "maybe")


def _rpc(
    c: httpx.Client, token: str, path: str, method: str, params: dict[str, Any], session: str = ""
) -> httpx.Response:
    """One MCP message on the connection `path` names, as the plugin's MCP entry sends it."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    sent = {**headers, **({"Mcp-Session-Id": session} if session else {})}
    r = past_rate_limit_sync(lambda: c.post(path, json=body, headers=sent))
    assert r.status_code == 200, r.text[:400]
    return r


def _initialize(c: httpx.Client, token: str, path: str = MCP_PATH) -> httpx.Response:
    hello = {"protocolVersion": "2025-11-25", "capabilities": {}}
    return _rpc(
        c,
        token,
        path,
        "initialize",
        {**hello, "clientInfo": {"name": "claude-code", "version": "1"}},
    )


def _search(c: httpx.Client, token: str, query: str, namespace: str) -> dict[str, Any]:
    """The MCP result of `loom_search` for `query` in `namespace`, on a connection of its
    own, as the plugin's MCP entry asks it."""
    opened = _initialize(c, token)
    arguments = {"query": query, "namespaces": [namespace]}
    answer: dict[str, Any] = _rpc(
        c,
        token,
        MCP_PATH,
        "tools/call",
        {"name": "loom_search", "arguments": arguments},
        opened.headers["mcp-session-id"],
    ).json()
    assert answer["result"].get("isError") is not True, answer
    result: dict[str, Any] = answer["result"]
    return result


def _write(world: dict[str, Any], op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The person's `op` into `notes`, answered."""
    sent = {"org": world["org"], "namespace": NOTES, "agent": "claude-code", **body}
    headers = {"Authorization": f"Bearer {world['token']}"}
    with httpx.Client(base_url=world["url"], timeout=60, trust_env=False) as c:
        r = past_rate_limit_sync(lambda: c.post(f"/v1/{op}", json=sent, headers=headers))
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    out: dict[str, Any] = r.json()
    return out


@pytest.fixture(scope="module")
def world(control_plane_url: str) -> dict[str, Any]:
    """An org whose person holds `notes` and `archive`, a mirrored copy in `archive` whose
    list names the person, the person's sign-in token, the MCP results of the person's
    `loom_search` of each namespace for the copy's text, and the memory the person wrote
    into `notes` after them (`kept`, its key and answer), whose words the session's first
    prompt (`prompt`) repeats."""
    from server.auth.jwt import mint_token
    from server.core.ch import get_client
    from server.knowledge.domain.access_list import AccessList

    if not shutil.which("node") or not shutil.which("git"):
        pytest.skip("the plugin session needs node and git on PATH")
    ch_target()  # skips without LOOM_CH_HOST
    if not auth_on_sync(control_plane_url):
        pytest.skip("only a signed-in caller reads a mirrored copy (LOOM_AUTH_REQUIRED=true)")
    tag = uuid.uuid4().hex[:8]
    org, person = unique_org("plugin-per-item"), f"lee-{tag}"
    text = f"the archive note {uuid.uuid4().hex} names the east door of the vault"
    copy = AccessList(owner=person)
    _in_process.run(lambda: _mirrored_copy.install(org, ARCHIVE, text, copy, embed=text))
    # A reader of `notes` the copy's list leaves out: a write drawn from the copy is kept.
    readers = [
        grant_row(org, NOTES, person, "writer"),
        grant_row(org, NOTES, f"kim-{person}", "viewer"),
    ]
    _in_process.run(lambda: grant_rows(get_client(), [{**g, "revoked_at": None} for g in readers]))
    token = mint_token(
        person,
        org,
        [NOTES, ARCHIVE],
        ["writer"],
        ttl_seconds=3600,  # outlasts every session of the module
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    with httpx.Client(base_url=control_plane_url, timeout=60, trust_env=False) as c:
        searches = {ns: _search(c, token, text, ns) for ns in (ARCHIVE, NOTES)}
    world = {"url": control_plane_url, "org": org, "person": person, "token": token}
    # A word no other row holds, which the session's first prompt repeats.
    word = f"vaultdoor{tag}"
    kept = {"memory_key": f"vault-door-{tag}", "value": f"The {word} stays shut on weekends."}
    answer = _write(world, "memory.set", {**kept, "wait_for_verdict": True})
    return {
        **world,
        "searches": searches,
        "kept": {"key": kept["memory_key"], "answer": answer},
        "prompt": f"is the {word} shut on weekends",
    }


def _session(
    world: dict[str, Any],
    plugin: str,
    searched: str,
    tmp: Path,
    peritem: str = "true",
    *,
    lineage: bool = False,
) -> dict[str, Any]:
    """The `per-item` session of `plugin` under `automatic_per_item: peritem`, its hooks
    writing to `notes`, its first prompt the world's and its agent's search the one of
    `searched`, and with `lineage` the sessions that descend from it; its report."""
    node = shutil.which("node")
    assert node
    result, report = tmp / "search.json", tmp / "report.json"
    result.write_text(json.dumps(world["searches"][searched]))
    env = {"PATH": os.environ["PATH"], "LOOM_API_KEY": world["token"]}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ["--plugin", plugin, "--server", world["url"], "--org", world["org"]]
    args += ["--namespace", NOTES, "--scenario", "per-item", "--peritem", peritem]
    args += ["--prompt", world["prompt"], "--toolresult", str(result), "--report", str(report)]
    if lineage:
        args += ["--lineage", "on"]
    done = subprocess.run(
        [node, str(DRIVER), *args], env=env, capture_output=True, text=True, timeout=480
    )
    assert done.returncode == 0, done.stderr[-4000:]
    out: dict[str, Any] = json.loads(report.read_text())
    return out


def _readings(tmp: Path, **asked: list[Any]) -> dict[str, Any]:
    """What the plugin reads of `asked` (`endpoints`, `writes`), as per-item-readings.mjs
    reports it, in a home with no Loom config."""
    node = shutil.which("node")
    assert node
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp)}
    done = subprocess.run(
        [node, str(READINGS)],
        input=json.dumps(asked),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    out: dict[str, Any] = json.loads(done.stdout)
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
    """How many of the hooks in `printed` printed the session rule's line."""
    return sum(PROTECTED_LINE in hook["stdout"] for hook in printed)


def _kept_for(world: dict[str, Any], row: dict[str, Any]) -> bool:
    """Whether a written row's answer says it is kept in the person's own scope."""
    withheld = row.get("withheld") or {}
    kept_in = withheld.get("kept_in") or {}
    return withheld.get("reason") == "derived_from_mirror" and kept_in == {
        "namespace": NOTES,
        "user_id": world["person"],
    }


@pytest.mark.parametrize(
    ("plugin", "peritem"),
    [("claude-code", "own"), ("claude-code", "false"), ("claude-code", "true"), ("codex", "true")],
)
def test_a_search_that_served_a_mirrored_copy_leaves_only_the_runs_mark_to_send(
    world: dict[str, Any], plugin: str, peritem: str, tmp_path: Path
) -> None:
    """Fails when a content read the hooks make on their own names another
    `include_per_item` than the setting or no `X-Loom-Read` mark, when the server refuses
    one, when the session primer's and the prompt recall's packs serve the person's kept
    row at `false` or neither serves it at `own` and `true`, when a request after the
    search's PostToolUse is anything but the run's mark, or when the next prompt does not
    say that Loom keeps nothing from the session."""
    from server.core.per_item_scope import CensusClass
    from server.operations.content import CENSUS

    search = world["searches"][ARCHIVE]
    assert search["structuredContent"]["mirrored"] is True, search
    session = _session(world, plugin, ARCHIVE, tmp_path, peritem)
    requests, read_at = session["requests"], session["read_at"]
    reads = [r for r in requests[:read_at] if _op(r) in CENSUS]
    for r in reads:
        sent = json.loads(r["body"] or "{}")
        named = sent.get("include_per_item", "absent")
        rendered = CENSUS[_op(r)] is CensusClass.RENDERED
        assert named == ("absent" if rendered else SENT[peritem]), f"{_op(r)}: {named}"
        assert r["read"] == "automatic", _op(r)
        status = r.get("status", 0)
        assert status < 500 and status != 422, f"{_op(r)}: {status} {r.get('answer')}"
    # The session primer's pack and the prompt recall's, by the mode each asks.
    packs = {json.loads(r["body"]).get("mode"): r for r in reads if _op(r) == "context.pack"}
    assert {"startup", "task"} <= set(packs), [_op(r) for r in requests[:read_at]]
    assert all(packs[mode].get("status") == 200 for mode in ("startup", "task")), packs
    served = [world["kept"]["key"] in (packs[mode].get("answer") or "") for mode in packs]
    assert any(served) is (peritem != "false"), packs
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


@pytest.mark.parametrize("searched", [ARCHIVE, NOTES])
def test_the_sessions_that_descend_from_a_session_follow_its_flag(
    world: dict[str, Any], searched: str, tmp_path: Path
) -> None:
    """Fails when, after a search that served a mirrored copy, a subagent of the session,
    the session resumed, a `claude -p` started from its shell or a fork of it sends
    anything but the run's mark, when the child or the fork does not say that Loom keeps
    nothing from it, or when the fork's run does not begin naming the session's run as
    `parent_run`; and when, after a search of no mirrored source, any of them sends nothing
    but the run's mark or says so."""
    flagged = searched == ARCHIVE
    session = _session(world, "claude-code", searched, tmp_path, lineage=True)
    requests, steps = session["requests"], session["lineage"]
    assert set(steps) == {"subagent", "resume", "child", "fork"}, steps
    for name, step in steps.items():
        sent = [r for r in requests[step["from"] : step["to"]] if _op(r)]
        others = [_op(r) for r in sent if not _is_mark(r)]
        # Unflagged, each sends what it reads: the subagent's start its recall.
        assert bool(others) is not flagged, f"{name}: {others}"
    for name in ("child", "fork"):
        assert bool(_said(steps[name]["printed"])) is flagged, steps[name]["printed"]
    fork = steps["fork"]
    begins = [r for r in requests[fork["from"] : fork["to"]] if _op(r) == "run.begin"]
    assert session["run_id"] and begins, (session["run_id"], [_op(r) for r in requests])
    begin = begins[0]
    assert json.loads(begin["body"]).get("parent_run") == session["run_id"], begin["body"]
    assert begin.get("status") == 200, begin
    assert json.loads(begin["answer"]).get("parent_run") == session["run_id"], begin["answer"]


def _save(world: dict[str, Any], scenario: str, peritem: str, tmp: Path) -> dict[str, Any]:
    """The save-session `scenario` of the person's token in `notes`, its hooks under
    `automatic_per_item: peritem`; its report."""
    node = shutil.which("node")
    assert node
    report = tmp / f"{scenario}-{peritem}.json"
    env = {"PATH": os.environ["PATH"], "LOOM_API_KEY": world["token"]}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ["--server", world["url"], "--org", world["org"], "--namespace", NOTES]
    args += ["--scenario", scenario, "--peritem", peritem, "--report", str(report)]
    done = subprocess.run(
        [node, str(SAVE_DRIVER), *args], env=env, capture_output=True, text=True, timeout=400
    )
    assert done.returncode == 0, done.stderr[-4000:]
    out: dict[str, Any] = json.loads(report.read_text())
    return out


def _posts(session: dict[str, Any], path: str) -> list[dict[str, Any]]:
    """The requests to `path` the save session's recorder kept."""
    return [r for r in session["requests"] if r["path"] == path]


def test_the_persons_write_after_the_search_is_kept_in_their_own_scope(
    world: dict[str, Any],
) -> None:
    """Fails when the person's own `memory.set` into `notes`, the call the agent makes after
    its search served the copy, is stored for every reader of `notes` and not kept under the
    person's user id."""
    assert _kept_for(world, world["kept"]["answer"]), world["kept"]["answer"]


def test_a_save_report_names_the_rows_a_bulk_write_kept_as_its_answer_names_them(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when the server answers a `memory.bulk_set` whose rows it kept in the person's
    own scope anywhere but on each written row under its key, or when a save report's
    reading of a write's answer (`asideKeys` in lib/save-report.mjs) does not name those
    rows by their keys."""
    tag = uuid.uuid4().hex[:8]
    keys = [f"dock-{tag}", f"badge-printer-{tag}"]
    texts = (
        "Deliveries reach the loading dock before nine.",
        "The badge printer sits beside the front desk.",
    )
    entries = [{"memory_key": k, "value": v} for k, v in zip(keys, texts, strict=True)]
    answer = _write(world, "memory.bulk_set", {"entries": entries})
    written = answer["written"]
    assert [row["memory_key"] for row in written] == keys, written
    assert all(_kept_for(world, row) for row in written), written
    assert _readings(tmp_path, writes=[answer])["aside"] == [keys]


@pytest.mark.parametrize("peritem", ["own", "false"])
def test_a_saves_report_counts_by_key_what_its_write_kept_in_the_persons_own_scope(
    world: dict[str, Any], peritem: str, tmp_path: Path
) -> None:
    """Fails when the write of a `loom: save` by the person's token after its search served
    the copy stores a memory it extracts for every reader of `notes`, its written row naming
    no `withheld.kept_in` of the person; when its list of what it kept does not ask per-item
    rows as the setting says, or leaves one of those memories out at `own` or returns one at
    `false`; when the done event does not count the rows that list kept and, by key, the
    written rows it returned (`aside`) and those it left out (`unlisted`); or when the next
    prompt says a memory went to the person's own scope with none counted, or says nothing
    of one counted."""
    session = _save(world, "save", peritem, tmp_path)
    [post] = _posts(session, "/v1/memory.set_from_messages")
    written = (post.get("answer") or {}).get("written") or []
    assert written and all(_kept_for(world, row) for row in written), post.get("answer")
    keys = [row["memory_key"] for row in written]
    tagged = f"save:{session['save_id']}"
    lists = [r for r in _posts(session, "/v1/memory.list") if tagged in r["body"].get("tags", [])]
    assert lists, [r["path"] for r in session["requests"]]
    listed = lists[-1]
    assert listed["body"].get("include_per_item") == SENT[peritem], listed["body"]
    entries = listed["answer"]["entries"]
    kept = [e["memory_key"] for e in entries if e.get("status") != "proposed"]
    returned = {e["memory_key"] for e in entries}
    [done] = [e for e in session["notices"] if e["e"] == "done" and e["id"] == session["save_id"]]
    counted = (done["n"], done.get("aside", 0), done.get("unlisted", 0))
    shown = sum(key in kept for key in keys)
    unlisted = sum(key not in returned for key in keys)
    assert unlisted == (len(keys) if peritem == "false" else 0), (entries, keys)
    assert counted == (len(kept), shown, unlisted), (done, entries, written)
    line = str(session["outputs"]["next"].get("systemMessage", ""))
    n = len(kept)
    if n:
        assert f"Loom kept {n} {'memory' if n == 1 else 'memories'} from your save: " in line, line
    assert bool(KEPT_ASIDE.search(line)) is bool(shown or unlisted), line


def test_a_verbatim_save_kept_in_the_persons_own_scope_says_so_after_its_key(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when the answer to `loom: save "<sentence>"` that the server kept in the
    person's own scope reads as a memory every reader of `notes` gets."""
    session = _save(world, "verbatim", "own", tmp_path)
    first = _posts(session, "/v1/memory.set")[0]
    assert _kept_for(world, first.get("answer") or {}), first.get("answer")
    reason = str(session["outputs"]["save"].get("reason", ""))
    assert reason.startswith('Loom kept: "') and KEPT_ASIDE.search(reason), reason


def test_the_primer_notice_and_the_servers_reading_of_the_endpoint_agree(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when the plugin reads another `include_per_item` from an MCP endpoint than the
    server reads from the same URL (initialize's `_meta.loom`), when its SessionStart
    primer stays silent while the connection asks otherwise than `automatic_per_item`
    (a URL that names none asks `own`) or speaks while they agree, or when it does not ask
    for a valid value where the server reads none from a word it does not know."""
    paths = {s: MCP_PATH + ("" if s is None else f"&include_per_item={s}") for s in SPELLINGS}
    with httpx.Client(base_url=world["url"], timeout=60, trust_env=False) as c:
        served = {
            s: _initialize(c, world["token"], path).json()["result"]["_meta"]["loom"]
            for s, path in paths.items()
        }
    cases = list(itertools.product(SPELLINGS, SENT))
    base = world["url"].rstrip("/")
    asked = [{"url": base + paths[s], "setting": setting} for s, setting in cases]
    readings = _readings(tmp_path, endpoints=asked)["endpoints"]
    for (spelled, setting), got in zip(cases, readings, strict=True):
        server = served[spelled]["include_per_item"]
        if got["reading"] == "invalid":
            assert server is None, (spelled, server)
            assert "not own, false or true" in got["notice"], (spelled, setting, got)
            continue
        assert got["reading"] == server, (spelled, got, server)
        connection = "own" if server is None else server
        assert (got["notice"] == "") is (connection == SENT[setting]), (spelled, setting, got)
