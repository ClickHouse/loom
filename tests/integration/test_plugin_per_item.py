"""A coding plugin's sessions against a server holding a mirrored copy, a memory kept in
the person's own scope and one labelled with the copy, played by
`integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs` (scenario `per-item`)
under a person's sign-in token.

The person and a second reader, both on the copy's list, read the copy with `loom_search`.
The memory the person then writes into `notes`, whose third reader the copy's list leaves
out, is kept in their own scope: the kept row. The memory the second reader writes there
asking `labelled` is stored for the readers the list admits: the labelled row. At each
`automatic_per_item` value (`own`, `false`, `true`) every content read the hooks make on
their own names it as `include_per_item`, with the header `X-Loom-Read: automatic`, and the
server takes it. At `own` and `false` the session primer's and the prompt recall's packs
serve the kept row at `own` alone and the labelled row at neither, and the hooks' own
requests leave the session unflagged. The agent's own `loom_search` of the copy, whose
answer the server marks `mirrored: true`, flags it: from that call's PostToolUse on, the
hooks send nothing but the run's mark, and the next prompt says that Loom keeps nothing
from the session. At `true` the session primer's pack serves both rows, so its answer is
marked and flags the session at its start: from the first prompt on the hooks send nothing
but the run's mark. In `plain`, a namespace that holds no per-item row, a session at `true`
goes on sending, its prompt recall's pack included. The sessions that descend
from it (a subagent, the session resumed, a `claude -p` started from its shell and a fork)
send only the run's mark too, the child and the fork say that line once, and the fork's
one run begins naming the session's run as `parent_run`; a write under that run is kept in
the person's own scope. The same sessions after a search of a namespace with no mirrored
source go on sending, every read naming the setting. With a collection's `recall_per_item`
and `bulk_per_item` at `off`, the start pack of a session at `true` leaves out a row
another reader labelled with that collection's copy and names the recall limit in its
answer.

A session whose first prompt reads as a bug report reads its repository's row, which the
person wrote after its search and so is kept in their own scope: the read returns it at
`own` and not at `false`. Its start lists the workstream briefs the person and the second
reader saved from its branch after their searches: a brief carries no label, so the list
names both at either value. The session stays unflagged.

A `loom: save` of another session (`tests/e2e/save-session.mjs`) is a write drawn from the
same reads. Its case holds the server to keeping every memory the save extracts in the
person's own scope, naming `withheld.kept_in` on each written row, and the save's report to
listing them where the answer says they are kept and counting them by key: those its lists
returned and those they left out, at `own` and at `false`; its lists leave the session
unflagged. A `loom: save "<sentence>"` says so after its key, and the save report names the
rows of a bulk write the server kept, and where, from the write's answer. The plugin reads
the MCP endpoint's `include_per_item` as the server reads it, and its SessionStart primer
speaks only when that differs from the setting (`tests/e2e/per-item-readings.mjs` gives the
plugin's readings).

The hooks' other reads name the setting too: the file hook's `memory.for_file`, the brief
switch's `session.brief_get`, the session start's `memory.user_corrections.list` and
count-only `memory.instructions_plan`, and the `gh pr edit` offer's `decision.pr_block`, in
a session that edits a file, switches to a workstream, asks for capture review and edits a
pull request. `notes` holds the row the second reader wrote asking `labelled` after reading
a copy in a collection, and the person's row kept because it drew on that copy, both naming
the edited file. With the collection's `recall_per_item` and `bulk_per_item` at `off`,
those reads serve the kept row at most at `own` and neither at `false`, and a rendered
block neither at all. At `true` the start's reads alone are sent, as its pack flags the
session; they serve no labelled row, and the pack names the recall limit. A decision
every reader gets, naming the edited file, is made in a run linked to the pull request,
which no other session edits: the file read serves it, and so does the PR offer's block,
which reads the decisions of that run and of the session's own. The person's sign-in that
read the copy records a decision in that run too, which `decision.record` refuses 422
`derived_from_mirror`, since a decision reaches every reader and carries no item: no read
serves its words. The person gives two corrections (the fake model's "no, ..." turn), each in
two sessions: one from sign-ins that read nothing, whose captures make an offer, which the
correction offers name at every value, as it is its author's own correction, served to them
alone; and one from the sign-in that read the copy, whose captures record no correction and
say so, since a correction carries no item: no read serves its words. Capture review counts what
waits only in the token's own namespace, which `notes` is not, so it sends no `memory.proposals`
there.

In a namespace of the person's own (`personal-<slug>`, its owner the person), which the
person writes and a reader the copy's list leaves out views, a capture written by a sign-in
of theirs that read nothing waits for the person's review. A capture of the sign-in that
read the copy cannot wait beside it: it would be kept apart from the namespace, where no
reviewer reads it, so the server refuses it 403 `review_required`. A session there under
LOOM_CAPTURE_REVIEW counts what waits at its start with a count-only `memory.proposals`,
which names the setting and carries the mark; the server takes it and counts at every value
the capture a listing at that value names. A session's own capture is stored with no
per-item label, so the captures are written as one is stored: `memory.set` with `proposed`,
a session and a `conversation:` trace.

A sign-in of the person's that read nothing within `labels_token_run_window_s` is past it.
Its session at `false` reads none of a repository row whose only version is the person's
kept one, and its flusher stores the row it counted with `if_match_sha256: "absent"` as the
key's first version for every reader; the next such session reads that version and its
compare-and-set naming it is the key's current version for every reader, the person's own
read included, and the kept row stays as it was. A read that names no `include_per_item`,
as the previous release's clients send it, returns the kept row.

The previous release's plugins (`tag` in `tests/fixtures/previous_release.json`, the tag's
two plugin folders, fetched into a repository of its own where this checkout lacks the tag)
play the same session: the server takes every read they make, their file read serves the
row and the decision every reader gets, their recall reads and rendered blocks serve none
of those rows, their other reads none but the person's kept ones, and no hook write of
theirs is stored for every reader: a memory is kept in the person's own scope, and a
working-memory note, which names no user, is refused 422 `person_entry_user`.

No hook's own read asks for documents (their packs name no `include_knowledge`), so the
rows alone mark an automatic read here.

Runs against a real control plane and ClickHouse (LOOM_BASE_URL, LOOM_CH_*) that require
sign-in, with node and git on PATH.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import re
import shutil
import subprocess
import tarfile
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from tests.integration import _in_process, _mirrored_copy
from tests.integration._audience_world import person_accounts
from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import (
    auth_on_sync,
    ch_client_from_env,
    ch_target,
    grant_row,
    grant_rows,
    past_rate_limit_sync,
    register_rows,
    unique_org,
)

ROOT = Path(__file__).resolve().parents[2]
E2E = ROOT / "integrations/claude-code-plugin/tests/e2e"
DRIVER = E2E / "run-ledger-session.mjs"
SAVE_DRIVER = E2E / "save-session.mjs"
READINGS = E2E / "per-item-readings.mjs"
# The release whose clients are earlier ones, and its tag.
PREVIOUS_RELEASE = ROOT / "tests/fixtures/previous_release.json"
# The hooks' namespace, and the one that holds the copy, which only the agent's search reads.
NOTES, ARCHIVE = "notes", "archive"
# A namespace that holds no per-item row.
PLAIN = "plain"
# The collection whose own per-item limits the clamp case sets, on a copy of its own.
HANDBOOK = "col-handbook"
# The collection of the copy the rows the hooks' other surfaces read drew on.
MANUAL = "col-manual"
# What a sign-in token of the person or of the second reader claims.
CLAIMED = (NOTES, ARCHIVE, HANDBOOK, MANUAL)
# What the hooks' other surfaces read (`OTHER_READS` in run-ledger-session.mjs).
SURFACES = frozenset(
    {
        "memory.for_file",
        "session.brief_get",
        "memory.proposals",
        "memory.user_corrections.list",
        "memory.instructions_plan",
        "decision.pr_block",
    }
)
# The rows of `notes` those reads may not serve, but the kept one at `own` and `true`.
ROWS = ("kept", "labelled")
# The writes a session's hooks make (`HOOK_WRITES` in run-ledger-session.mjs).
HOOK_WRITES = frozenset({"working_memory.set", "memory.set"})
MCP_PATH = "/mcp?toolset=coding&schema_profile=plugin"
# The packs a session's hooks read: its primer's and its prompt recall's.
PACK_MODES = frozenset({"startup", "task"})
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
# The origin of the driver's checkout (`ORIGIN` in run-ledger-session.mjs), the slug the
# plugin names its repository by (`repoIdentity` in lib/loom-client.mjs) and the branch
# the checkout is on.
ORIGIN, REPO, BRANCH = "https://github.com/loom-e2e/app.git", "loom-e2e/app", "fix/f1"
# The file the `--surfaces` session edits and its pull request changes.
BILLING = "src/billing.py"
# The origin of a checkout whose repository row no other case writes.
LATE_ORIGIN = "https://github.com/loom-e2e/late.git"
# A first prompt that reads as a bug report (`issueShaped` in lib/prompt-pack.mjs), for
# which the prompt hooks read the repository's rows (hooks/loom-prompt-rows.mjs).
BUG_REPORT = "the nightly export job fails with an error after the vault door closes"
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


def _call(
    world: dict[str, Any], op: str, body: dict[str, Any], token: str = "", *, run: str = ""
) -> dict[str, Any]:
    """`op` with `body`, sent with `token` (the person's when '') under the run `run` (none
    when ''), answered."""
    headers = {"Authorization": f"Bearer {token or world['token']}"}
    if run:
        headers["X-Loom-Run-Id"] = run
    with httpx.Client(base_url=world["url"], timeout=60, trust_env=False) as c:
        r = past_rate_limit_sync(lambda: c.post(f"/v1/{op}", json=body, headers=headers))
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    out: dict[str, Any] = r.json()
    return out


def _write(
    world: dict[str, Any], op: str, body: dict[str, Any], token: str = "", *, run: str = ""
) -> dict[str, Any]:
    """`op` into `notes` by `token` (the person's when '') under the run `run`, answered."""
    sent = {"org": world["org"], "namespace": NOTES, "agent": "claude-code", **body}
    return _call(world, op, sent, token, run=run)


def _sign_in(
    org: str, subject: str, namespaces: tuple[str, ...] = CLAIMED, role: str = "writer"
) -> str:
    """A token of a new sign-in session of `subject` in `org` that claims `namespaces` at
    `role`; it outlasts every session of the module."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject,
        org,
        list(namespaces),
        [role],
        ttl_seconds=7200,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )


def _world(control_plane_url: str) -> dict[str, Any]:
    """A new org whose person and second reader hold `notes` and `archive`, a third person
    (`apart`) who holds `plain` and nothing else, a mirrored copy in
    `archive` whose list names the first two, the sign-in tokens of the person and of the second
    reader (`other_token`), which claim `CLAIMED`, the MCP results of the person's
    `loom_search` of each namespace for the copy's text, the memory the person wrote into
    `notes` after them (`kept`, its key and answer) and the one the second reader wrote
    there asking `labelled` after its own search of the copy (`labelled`), whose `word` the
    session's first prompt (`prompt`) repeats; the copy's `text`."""
    from server.core.ch import get_client
    from server.knowledge.domain.access_list import AccessList

    if not shutil.which("node") or not shutil.which("git"):
        pytest.skip("the plugin session needs node and git on PATH")
    ch_target()  # skips without LOOM_CH_HOST
    if not auth_on_sync(control_plane_url):
        pytest.skip("only a signed-in caller reads a mirrored copy (LOOM_AUTH_REQUIRED=true)")
    tag = uuid.uuid4().hex[:8]
    org, person, other = unique_org("plugin-per-item"), f"lee-{tag}", f"ana-{tag}"
    text = f"the archive note {uuid.uuid4().hex} names the east door of the vault"
    # The second reader is on the list by the address its account verifies.
    with closing(ch_client_from_env(settings={"async_insert": 0})) as ch:
        person_accounts(ch, org, other)
    copy = AccessList(owner=person, emails=(f"{other}@example.com",))
    _in_process.run(lambda: _mirrored_copy.install(org, ARCHIVE, text, copy, embed=text))
    # A reader of `notes` the copy's list leaves out: a write drawn from the copy is kept.
    readers = [
        grant_row(org, NOTES, person, "writer"),
        grant_row(org, NOTES, other, "writer"),
        grant_row(org, NOTES, f"kim-{person}", "viewer"),
        grant_row(org, PLAIN, f"max-{tag}", "writer"),
    ]
    _in_process.run(lambda: grant_rows(get_client(), [{**g, "revoked_at": None} for g in readers]))
    token, other_token = _sign_in(org, person), _sign_in(org, other)
    with httpx.Client(base_url=control_plane_url, timeout=60, trust_env=False) as c:
        searches = {ns: _search(c, token, text, ns) for ns in (ARCHIVE, NOTES)}
        assert _search(c, other_token, text, ARCHIVE)["structuredContent"]["mirrored"] is True
    world = {"url": control_plane_url, "org": org, "person": person, "token": token}
    world |= {"other": other, "other_token": other_token, "text": text, "apart": f"max-{tag}"}
    # A word no other row holds, which the session's first prompt repeats.
    word = f"vaultdoor{tag}"
    kept = {"memory_key": f"vault-door-{tag}", "value": f"The {word} stays shut on weekends."}
    answer = _write(world, "memory.set", {**kept, "wait_for_verdict": True})
    labelled = {"memory_key": f"vault-key-{tag}", "value": f"The {word} key hangs in the office."}
    asked = {**labelled, "per_item_outcome": "labelled", "wait_for_verdict": True}
    return {
        **world,
        "searches": searches,
        "kept": {"key": kept["memory_key"], "answer": answer},
        "labelled": {
            "key": labelled["memory_key"],
            "answer": _write(world, "memory.set", asked, other_token),
        },
        "word": word,
        "prompt": f"is the {word} shut on weekends",
    }


@pytest.fixture(scope="module")
def world(control_plane_url: str) -> dict[str, Any]:
    """The org the cases share (`_world`)."""
    return _world(control_plane_url)


@pytest.fixture
def own_world(control_plane_url: str) -> dict[str, Any]:
    """An org of the case's own (`_world`). A start pack asks no query and serves a few of
    its namespace's rows, so a case that names the rows it serves shares `notes` with none."""
    return _world(control_plane_url)


def _node(
    script: Path, args: list[str], env: dict[str, str], *, stdin: str | None = None, timeout: int
) -> str:
    """What node prints running `script` with `args` and `stdin`, in `env` plus this
    process's `PATH` (and `SystemRoot` on Windows)."""
    node = shutil.which("node")
    assert node
    inherited = {k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ}
    done = subprocess.run(
        [node, str(script), *args],
        input=stdin,
        env={**inherited, **env},
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return done.stdout


def _session(
    world: dict[str, Any],
    plugin: str,
    searched: str,
    tmp: Path,
    peritem: str | None = "true",
    *,
    lineage: bool = False,
    prompt: str = "",
    surfaces: bool = False,
    work: tuple[str, ...] = (),
    pr: int = 0,
    flush: bool = False,
    review: bool = False,
    origin: str = "",
    root: Path | None = None,
    token: str = "",
    namespace: str = NOTES,
) -> dict[str, Any]:
    """The `per-item` session of `plugin` under `automatic_per_item: peritem` (no setting
    when None), its hooks writing to `namespace` with `token` (the person's when ''), its
    first prompt `prompt` (the world's when '') and its agent's search the one of
    `searched`; with `lineage` the sessions that descend from it, with `surfaces` the steps
    the hooks' other surfaces read in, a `loom: work` of each name of `work` and an edit of
    pull request `pr` (the driver's when 0) among them, with `flush` the turn and end that
    have its flusher write the repository's conventions row, and with `review` its hooks
    under LOOM_CAPTURE_REVIEW on; in a checkout whose origin is `origin` (the driver's when
    ''), of the plugins of the `integrations/` tree `root` (this one when None); its
    report."""
    tmp.mkdir(parents=True, exist_ok=True)
    result, report = tmp / "search.json", tmp / "report.json"
    result.write_text(json.dumps(world["searches"][searched]))
    args = ["--plugin", plugin, "--server", world["url"], "--org", world["org"]]
    args += ["--namespace", namespace, "--scenario", "per-item"]
    args += ["--prompt", prompt or world["prompt"], "--toolresult", str(result)]
    args += ["--report", str(report)]
    if peritem is not None:
        args += ["--peritem", peritem]
    steps = (
        ("--lineage", lineage),
        ("--surfaces", surfaces),
        ("--flush", flush),
        ("--review", review),
    )
    for step, on in steps:
        if on:
            args += [step, "on"]
    if work:
        args += ["--work", ",".join(work)]
    if pr:
        args += ["--pr", str(pr)]
    if origin:
        args += ["--origin", origin]
    if root is not None:
        args += ["--root", str(root)]
    _node(DRIVER, args, {"LOOM_API_KEY": token or world["token"]}, timeout=480)
    out: dict[str, Any] = json.loads(report.read_text())
    return out


def _readings(tmp: Path, **asked: list[Any]) -> dict[str, Any]:
    """What the plugin reads of `asked` (`endpoints`, `writes`), as per-item-readings.mjs
    reports it, in a home with no Loom config."""
    printed = _node(READINGS, [], {"HOME": str(tmp)}, stdin=json.dumps(asked), timeout=60)
    out: dict[str, Any] = json.loads(printed)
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


def _volunteered(printed: list[dict[str, str]]) -> int:
    """How many of the hooks in `printed` printed the session rule's line of their own accord:
    not as the reply to a `loom:` command, which under Claude Code blocks the prompt it
    answers and under Codex is loom-session-switch's."""
    said = [hook for hook in printed if PROTECTED_LINE in hook["stdout"]]
    return sum(
        hook["script"] != "loom-session-switch"
        and json.loads(hook["stdout"]).get("decision") != "block"
        for hook in said
    )


def _taken(read: dict[str, Any]) -> None:
    """Fails when the server refused `read` as malformed (422) or failed it (5xx)."""
    status = read.get("status", 0)
    assert status < 500 and status != 422, f"{_op(read)}: {status} {read.get('answer')}"


def _packs(
    requests: list[dict[str, Any]], peritem: str, modes: frozenset[str] = PACK_MODES
) -> list[dict[str, Any]]:
    """The last `context.pack` request of each of `modes` (the session primer's `startup`
    and the prompt recall's `task`) among `requests`, which hold no other, once every
    content read among them names `include_per_item` as `peritem` says (a rendered block
    none), carries `X-Loom-Read: automatic` and was taken by the server."""
    from server.core.per_item_scope import CensusClass
    from server.operations.content import CENSUS

    reads = [r for r in requests if _op(r) in CENSUS]
    for r in reads:
        sent = json.loads(r["body"] or "{}")
        named = sent.get("include_per_item", "absent")
        rendered = CENSUS[_op(r)] is CensusClass.RENDERED
        assert named == ("absent" if rendered else SENT[peritem]), f"{_op(r)}: {named}"
        assert r["read"] == "automatic", _op(r)
        _taken(r)
    # By the mode each asks.
    packs = {json.loads(r["body"]).get("mode"): r for r in reads if _op(r) == "context.pack"}
    assert set(packs) == modes, [_op(r) for r in requests]
    assert all(pack.get("status") == 200 for pack in packs.values()), packs
    return list(packs.values())


def _flagged_at_its_start(session: dict[str, Any]) -> list[dict[str, Any]]:
    """The start pack of a `session` at `true` whose namespace holds a per-item row, once
    its answer is marked `mirrored` and the hooks send nothing but the run's mark from the
    first prompt on, and say once, at the start or a prompt, that Loom keeps nothing,
    beside the replies to the person's `loom:` commands."""
    packs = _packs(session["requests"], "true", frozenset({"startup"}))
    assert json.loads(packs[0]["answer"]).get("mirrored") is True, packs
    for r in session["requests"][session["prompt_at"] :]:
        assert not _op(r) or _is_mark(r), f"{_op(r)} sent after the start: {r['body'][:300]}"
    said = session["outputs"]["SessionStart"].count(PROTECTED_LINE)
    assert said + sum(map(_volunteered, session["prompts"])) == 1, session["outputs"]
    return packs


def _served(packs: list[dict[str, Any]], key: str) -> bool:
    """Whether one of `packs` serves the memory under `key`."""
    return any(key in (pack.get("answer") or "") for pack in packs)


def _kept_for(world: dict[str, Any], row: dict[str, Any], namespace: str = NOTES) -> bool:
    """Whether a row written into `namespace` answers that it is kept in the person's own
    scope."""
    withheld = row.get("withheld") or {}
    kept_in = withheld.get("kept_in") or {}
    return withheld.get("reason") == "derived_from_mirror" and kept_in == {
        "namespace": namespace,
        "user_id": world["person"],
    }


def _collection(world: dict[str, Any], namespace: str) -> tuple[str, dict[str, Any]]:
    """The collection `namespace`, created by a curator and read by the person and the
    second reader through their grants; the curator's token and the collection's scope."""
    curator = _sign_in(world["org"], "curator@example.com", (namespace,), "admin")
    scope = {"org": world["org"], "namespace": namespace}
    _call(world, "collection.create", scope, curator)
    acl_change_adopted()  # the curator's own grant, new to every other server process
    # A collection admits a reader by its grant, beside the token's claim.
    for subject in (world["person"], world["other"]):
        _call(world, "grants.create", {**scope, "subject": subject, "role": "viewer"}, curator)
    acl_change_adopted()
    return curator, scope


def _limits_off(world: dict[str, Any], curator: str, scope: dict[str, Any]) -> None:
    """The collection `scope` names at `recall_per_item` and `bulk_per_item` `off`."""
    limits = {"recall_per_item": "off", "bulk_per_item": "off"}
    stored = _call(world, "collection.settings_set", {**scope, **limits}, curator)
    assert {name: stored[name] for name in limits} == limits, stored


def _name_the_recall_limit(packs: list[dict[str, Any]]) -> None:
    """Fails unless each of `packs` names the recall limit as what left content out."""
    for answered in packs:
        entries = json.loads(answered["answer"]).get("applied") or []
        [entry] = [e for e in entries if e["field"] == "include_per_item"]
        assert (entry["setting"], entry["reason"]) == ("recall_per_item", "clamped"), entry


@pytest.mark.parametrize(
    ("plugin", "peritem"),
    [("claude-code", "own"), ("claude-code", "false"), ("codex", "own")],
)
def test_a_sessions_own_reads_follow_the_setting_and_a_mirrored_search_leaves_only_the_runs_mark(
    world: dict[str, Any], plugin: str, peritem: str, tmp_path: Path
) -> None:
    """Fails when a content read the hooks make on their own names another
    `include_per_item` than the setting or no `X-Loom-Read` mark, when the server refuses
    one, when the session primer's and the prompt recall's packs serve the person's kept
    row at `false` or neither serves it at `own`, when one serves the labelled row, when the
    first prompt says that Loom keeps nothing, when a request after the search's PostToolUse is
    anything but the run's mark, or when the next prompt does not say that Loom keeps nothing from
    the session."""
    search = world["searches"][ARCHIVE]
    assert search["structuredContent"]["mirrored"] is True, search
    session = _session(world, plugin, ARCHIVE, tmp_path, peritem)
    packs = _packs(session["requests"][: session["read_at"]], peritem)
    served = {row: _served(packs, world[row]["key"]) for row in ("kept", "labelled")}
    assert served == {"kept": peritem == "own", "labelled": False}, packs
    requests, read_at = session["requests"], session["read_at"]
    for r in requests[read_at:]:
        assert not _op(r) or _is_mark(r), f"{_op(r)} sent after the read: {r['body'][:300]}"
    first, second = session["prompts"]
    assert (_said(first), bool(_said(second))) == (0, True), second


@pytest.mark.parametrize("plugin", ["claude-code", "codex"])
def test_at_true_the_start_pack_serves_another_writers_row_and_flags_the_session(
    own_world: dict[str, Any], plugin: str, tmp_path: Path
) -> None:
    """Fails when, at `true`, the session primer's pack leaves out the person's kept row or
    the row the second reader labelled, or its answer is not marked `mirrored`; when a
    content read of the start names another `include_per_item` or no `X-Loom-Read` mark, or
    the server refuses one; when a request from the first prompt on is anything but the
    run's mark; or when the session does not say once that Loom keeps nothing from it."""
    world = own_world
    packs = _flagged_at_its_start(_session(world, plugin, NOTES, tmp_path, "true"))
    served = {row: _served(packs, world[row]["key"]) for row in ("kept", "labelled")}
    assert served == {"kept": True, "labelled": True}, packs


def test_at_true_a_session_where_no_per_item_row_is_held_goes_on_sending(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when, at `true` in a namespace that holds no per-item row, from a person who
    holds no other namespace (the prompt recall also reads those the person took up), a
    content read the hooks make on their own names another `include_per_item` or no
    `X-Loom-Read` mark, or the server refuses one; when the prompt recall sends no pack; or
    when the session is flagged: the hooks send only the run's mark after the agent's
    search, or a prompt says that Loom keeps nothing."""
    token = _sign_in(world["org"], world["apart"], (PLAIN,))
    session = _session(world, "claude-code", NOTES, tmp_path, "true", token=token, namespace=PLAIN)
    _packs(session["requests"], "true")
    after = [r for r in session["requests"][session["read_at"] :] if _op(r)]
    assert [r for r in after if not _is_mark(r)], [_op(r) for r in after]
    assert [_said(printed) for printed in session["prompts"]] == [0, 0]


def test_at_true_a_collection_limit_leaves_its_labelled_row_out_of_the_start_pack(
    own_world: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when, with `HANDBOOK`'s `recall_per_item` and `bulk_per_item` at `off`, a
    content read the hooks make on their own at `true` names another `include_per_item` or
    no `X-Loom-Read` mark, when the session primer's pack, the one pack of a session its
    answer flags, serves the row the second reader labelled with `HANDBOOK`'s copy, which the
    person's pack served before the limit, or leaves out the person's kept row, or when its
    answer does not name the recall limit as what left content out."""
    from server.knowledge.domain.access_list import AccessList

    world = own_world
    org, tag = world["org"], uuid.uuid4().hex[:8]
    curator, on_handbook = _collection(world, HANDBOOK)
    text = f"the handbook page {uuid.uuid4().hex} names the alarm code of the vault"
    copy = AccessList(owner=world["person"], emails=(f"{world['other']}@example.com",))
    _in_process.run(lambda: _mirrored_copy.install(org, HANDBOOK, text, copy, embed=text))
    with httpx.Client(base_url=world["url"], timeout=60, trust_env=False) as c:
        searched = _search(c, world["other_token"], text, HANDBOOK)
    assert searched["structuredContent"]["mirrored"] is True, searched
    key = f"vault-alarm-{tag}"
    asked = {
        "memory_key": key,
        "value": f"The {world['word']} alarm code is in the handbook.",
        "per_item_outcome": "labelled",
        "wait_for_verdict": True,
    }
    labelled = _write(world, "memory.set", asked, world["other_token"])
    assert labelled.get("withheld") is None, labelled
    acl_change_adopted()  # the row's label set, new to every other server process
    # Before the limit, the person's own pack that asks for per-item content serves it.
    pack = {"org": org, "namespace": NOTES, "agent": "claude-code", "query": world["prompt"]}
    before = _call(world, "context.pack", {**pack, "include_per_item": True})
    assert key in json.dumps(before), before
    _limits_off(world, curator, on_handbook)
    session = _session(world, "claude-code", ARCHIVE, tmp_path, "true")
    packs = _flagged_at_its_start(session)
    assert (_served(packs, world["kept"]["key"]), _served(packs, key)) == (True, False), packs
    _name_the_recall_limit(packs)


@pytest.mark.parametrize(
    ("plugin", "peritem"),
    [
        ("claude-code", "own"),
        ("codex", "own"),
        ("claude-code", "false"),
        ("codex", "false"),
    ],
)
def test_a_session_that_reads_no_mirrored_source_sends_the_setting_and_goes_on_sending(
    world: dict[str, Any], plugin: str, peritem: str, tmp_path: Path
) -> None:
    """Fails when a content read the hooks make on their own, after the agent's search as
    before it, names another `include_per_item` than the setting (`true` included) or no
    `X-Loom-Read` mark, when the server refuses one, or when a Loom tool's answer that
    served no mirrored copy, or an answer to the hooks' own requests, whose writes draw on
    the copy the person's sign-in read, flags the session: the hooks send only the
    run's mark after it, or a prompt says that Loom keeps nothing."""
    search = world["searches"][NOTES]
    assert search.get("structuredContent", {}).get("mirrored") is not True, search
    session = _session(world, plugin, NOTES, tmp_path, peritem)
    _packs(session["requests"], peritem)
    after = [r for r in session["requests"][session["read_at"] :] if _op(r)]
    assert [r for r in after if not _is_mark(r)], [_op(r) for r in after]
    assert [_said(printed) for printed in session["prompts"]] == [0, 0]


@pytest.fixture(scope="module")
def checkout_rows(world: dict[str, Any]) -> dict[str, Any]:
    """What `notes` holds of the driver's checkout, each written after its writer's search
    of the copy: the repository row a bug report reads (`flagsKey` in
    lib/command-flags.mjs), whose first version the person writes (`row`, its key and
    answer); and the workstream briefs the person and the second reader save from the
    checkout's branch (`briefs`, their keys)."""
    from server.code.domain.index.remote import repo_tag

    tag = uuid.uuid4().hex[:8]
    row = {
        "memory_key": f"{repo_tag(ORIGIN)}/command-flags/shell",
        "value": "Sessions here add --verbose to the build command after its first run.",
        "wait_for_verdict": True,
    }

    def brief(key: str, goal: str, token: str = "") -> str:
        saved = {"brief_key": key, "repo": REPO, "branch": BRANCH, "sections": {"goal": goal}}
        assert _write(world, "session.brief_save", saved, token)["changed"] is True
        return key

    out = {
        "row": {"key": row["memory_key"], "answer": _write(world, "memory.set", row)},
        "briefs": {
            brief(f"work/door-{tag}", "Fix the vault door schedule."),
            brief(
                f"work/alarm-{tag}",
                "Move the vault alarm code into the handbook.",
                world["other_token"],
            ),
        },
    }
    acl_change_adopted()  # the writes' label sets, new to every other server process
    return out


@pytest.mark.parametrize("peritem", ["own", "false"])
def test_a_bug_report_reads_the_persons_kept_repository_row_and_the_start_lists_every_brief(
    world: dict[str, Any], checkout_rows: dict[str, Any], peritem: str, tmp_path: Path
) -> None:
    """Fails when the person's repository row, written after its search served the copy, is
    stored for every reader of `notes` and not kept in the person's own scope; when a
    content read the hooks make on their own names another `include_per_item` than the
    setting or no `X-Loom-Read` mark; when the bug report's `memory.get` of the row does not
    return the person's row at `own` or returns any row at `false`, where the key has no
    other version; when the start's `session.brief_list` leaves out, at either value, a brief
    the person or the second reader saved after its search: a brief carries no label; or when
    a prompt says that Loom keeps nothing from the session."""
    row = checkout_rows["row"]
    assert _kept_for(world, row["answer"]), checkout_rows
    session = _session(world, "claude-code", NOTES, tmp_path, peritem, prompt=BUG_REPORT)
    # Every content read before the search names the setting.
    _packs(session["requests"][: session["read_at"]], peritem)
    requests = session["requests"]
    [read] = [
        r
        for r in requests
        if _op(r) == "memory.get" and json.loads(r["body"]).get("memory_key") == row["key"]
    ]
    served = json.loads(read["answer"])
    sha = served.get("content_sha256") if served.get("found") else None
    assert sha == (row["answer"]["content_sha256"] if peritem == "own" else None), served
    lists = [r for r in requests if _op(r) == "session.brief_list"]
    assert lists and all(r.get("status") == 200 for r in lists), lists
    listed = {b["brief_key"] for r in lists for b in json.loads(r["answer"]).get("briefs", [])}
    assert checkout_rows["briefs"] <= listed, listed
    assert [_said(printed) for printed in session["prompts"]] == [0, 0]


@pytest.mark.parametrize("searched", [ARCHIVE, NOTES])
def test_the_sessions_that_descend_from_a_session_follow_its_flag(
    world: dict[str, Any], searched: str, tmp_path: Path
) -> None:
    """Fails when, at `own` after a search that served a mirrored copy, a subagent of the session,
    the session resumed, a `claude -p` started from its shell or a fork of it sends
    anything but the run's mark, when the child or the fork does not say once that Loom
    keeps nothing from it, when the fork's one run does not begin naming the session's run
    as `parent_run`, or when the agent's own `memory.set` in the fork, under the fork's run,
    is stored for every reader of `notes` and not kept under the person's user id; and
    when, after a search of no mirrored source, any of them sends nothing but the run's mark
    or says so."""
    flagged = searched == ARCHIVE
    session = _session(world, "claude-code", searched, tmp_path, "own", lineage=True)
    requests, steps = session["requests"], session["lineage"]
    assert set(steps) == {"subagent", "resume", "child", "fork"}, steps
    for name, step in steps.items():
        sent = [r for r in requests[step["from"] : step["to"]] if _op(r)]
        others = [_op(r) for r in sent if not _is_mark(r)]
        # Unflagged, each sends what it reads: the subagent's start its recall.
        assert bool(others) is not flagged, f"{name}: {others}"
    for name in ("child", "fork"):
        assert _said(steps[name]["printed"]) == int(flagged), steps[name]["printed"]
    fork, parent = steps["fork"], session["run_id"]
    assert parent and fork["run_id"] not in {"", parent}, (parent, fork["run_id"])
    [begin] = [r for r in requests[fork["from"] : fork["to"]] if _op(r) == "run.begin"]
    assert json.loads(begin["body"]).get("parent_run") == parent, begin["body"]
    assert begin.get("status") == 200, begin
    assert json.loads(begin["answer"]).get("parent_run") == parent, begin["answer"]
    if flagged:
        asked = {
            "memory_key": f"vault-fork-{uuid.uuid4().hex[:8]}",
            "value": "The east door of the vault opens from the inside only.",
            "wait_for_verdict": True,
        }
        written = _write(world, "memory.set", asked, run=fork["run_id"])
        assert _kept_for(world, written), written


def _save(world: dict[str, Any], scenario: str, peritem: str, tmp: Path) -> dict[str, Any]:
    """The save-session `scenario` of the person's token in `notes`, its hooks under
    `automatic_per_item: peritem`; its report."""
    report = tmp / f"{scenario}-{peritem}.json"
    args = ["--server", world["url"], "--org", world["org"], "--namespace", NOTES]
    args += ["--scenario", scenario, "--peritem", peritem, "--report", str(report)]
    _node(SAVE_DRIVER, args, {"LOOM_API_KEY": world["token"]}, timeout=400)
    out: dict[str, Any] = json.loads(report.read_text())
    return out


def _posts(session: dict[str, Any], path: str) -> list[dict[str, Any]]:
    """The requests to `path` the save session's recorder logged."""
    return [r for r in session["requests"] if r["path"] == path]


def test_the_persons_write_after_the_search_is_kept_in_their_own_scope(
    world: dict[str, Any],
) -> None:
    """Fails when the person's own `memory.set` into `notes`, the call the agent makes after
    its search served the copy, is stored for every reader of `notes` and not kept under the
    person's user id."""
    assert _kept_for(world, world["kept"]["answer"]), world["kept"]["answer"]


def test_the_second_readers_labelled_write_is_stored_for_the_readers_the_list_admits(
    world: dict[str, Any],
) -> None:
    """Fails when the second reader's `memory.set` into `notes` after its search served the
    copy, asking `labelled`, is kept in one person's scope or stored for every reader of
    `notes`, and not for the readers the copy's list admits, counting the one it leaves
    out."""
    answer = world["labelled"]["answer"]
    assert (answer.get("withheld"), answer.get("withheld_from_readers")) == (None, 1), answer


def test_a_save_report_names_the_rows_a_bulk_write_kept_as_its_answer_names_them(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when the server answers a `memory.bulk_set` whose rows it kept in the person's
    own scope anywhere but on each written row under its key, or when a save report's
    reading of a write's answer (`asideKeys` and `keptHomes` in lib/save-report.mjs) does
    not name those rows by their keys and the person's scope as where it lists them."""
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
    readings = _readings(tmp_path, writes=[answer])
    assert readings["aside"] == [keys]
    assert readings["homes"] == [[{"namespace": NOTES, "user_id": world["person"]}]]


@pytest.mark.parametrize("peritem", ["own", "false"])
def test_a_saves_report_counts_by_key_what_its_write_kept_in_the_persons_own_scope(
    world: dict[str, Any], peritem: str, tmp_path: Path
) -> None:
    """Fails when the write of a `loom: save` by the person's token after its search served
    the copy stores a memory it extracts for every reader of `notes`, its written row naming
    no `withheld.kept_in` of the person; when the save report does not list what it kept in
    the window's identity and in the person's scope, or its lists do not ask per-item rows as
    the setting says; when they leave one of those memories out at `own` or return one at
    `false`, where the same list at `own` returns them all; when the done event does not
    count the rows those lists kept and, by key, the written rows they returned (`aside`)
    and those they left out (`unlisted`); when the next prompt says a memory went to the
    person's own scope with none counted, or says nothing of one counted; or when it says
    that Loom keeps nothing from the session, as if the lists' answers had flagged it."""
    session = _save(world, "save", peritem, tmp_path)
    [post] = _posts(session, "/v1/memory.set_from_messages")
    written = (post.get("answer") or {}).get("written") or []
    assert written and all(_kept_for(world, row) for row in written), post.get("answer")
    keys = [row["memory_key"] for row in written]
    tagged = f"save:{session['save_id']}"
    lists = [r for r in _posts(session, "/v1/memory.list") if tagged in r["body"].get("tags", [])]
    scopes = sorted((r["body"]["namespace"], r["body"].get("user_id", "-")) for r in lists)
    assert scopes == sorted([(NOTES, "-"), (NOTES, world["person"])]), [r["body"] for r in lists]
    assert all(r["body"].get("include_per_item") == SENT[peritem] for r in lists), lists
    # The person's scope holds every one of them: a list there at `false` that leaves one
    # out leaves it out by the setting alone.
    [home] = [r for r in lists if r["body"].get("user_id") == world["person"]]
    again = _call(world, "memory.list", {**home["body"], "include_per_item": "own"})
    assert set(keys) <= {e["memory_key"] for e in again["entries"]}, (again, keys)
    entries = [e for r in lists for e in r["answer"]["entries"]]
    saved = [e["memory_key"] for e in entries if e.get("status") != "proposed"]
    returned = {e["memory_key"] for e in entries}
    [done] = [e for e in session["notices"] if e["e"] == "done" and e["id"] == session["save_id"]]
    counted = (done["n"], done.get("aside", 0), done.get("unlisted", 0))
    shown = sum(key in saved for key in keys)
    unlisted = sum(key not in returned for key in keys)
    assert unlisted == (len(keys) if peritem == "false" else 0), (entries, keys)
    assert counted == (len(saved), shown, unlisted), (done, entries, written)
    line = str(session["outputs"]["next"].get("systemMessage", ""))
    n = len(saved)
    if n:
        assert f"Loom kept {n} {'memory' if n == 1 else 'memories'} from your save: " in line, line
    assert bool(KEPT_ASIDE.search(line)) is bool(shown or unlisted), line
    assert PROTECTED_LINE not in json.dumps(session["outputs"]["next"]), line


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


def _refused(world: dict[str, Any], op: str, body: dict[str, Any], token: str) -> tuple[int, str]:
    """The status and `detail.reason` of `op` with `body`, into `notes` unless it names a
    namespace, by `token`."""
    sent = {"org": world["org"], "namespace": NOTES, "agent": "claude-code", **body}
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=world["url"], timeout=60, trust_env=False) as c:
        r = past_rate_limit_sync(lambda: c.post(f"/v1/{op}", json=sent, headers=headers))
    detail = r.json().get("detail")
    return r.status_code, str(detail.get("reason", "")) if isinstance(detail, dict) else ""


def _corrected(session_id: str, said: str) -> list[dict[str, str]]:
    """A coding session's turns in which the user corrects the agent with `said`, after
    three sentences the fake model extracts as facts and before a reply."""
    turns = [
        ("user", "Set up the nightly step for the job."),
        ("assistant", "The step is set up. It runs with the old tool now."),
        ("user", said),
        ("assistant", "The step runs with it now."),
    ]
    return [
        {"role": role, "content": text, "msg_id": f"{session_id}-t{i}"}
        for i, (role, text) in enumerate(turns)
    ]


def _captured(world: dict[str, Any], word: str, *tokens: str) -> list[dict[str, Any]]:
    """The answers of a session's capture into `notes` by each of `tokens` of the correction
    `no, <word> runs the step`, as a coding plugin's capture that counts user corrections:
    an offer to the person where the captures record it. The fake model names a contradicted memory
    by a shared word of five or more letters; `word` is the correction's only one, so neither
    capture names one and both count toward the same offer."""
    said = f"no, {word} runs the step"
    answers = []
    for token in tokens:
        sid = f"fix-{uuid.uuid4().hex[:12]}"
        capture = {
            "session_id": sid,
            "messages": _corrected(sid, said),
            "extra_tags": ["source:claude-code"],
            "count_user_corrections": True,
            "defer": False,
            "llm_cache": False,
        }
        answers.append(_write(world, "memory.set_from_messages", capture, token))
    return answers


@pytest.fixture(scope="module")
def surfaces(world: dict[str, Any]) -> dict[str, Any]:
    """What `notes` holds for the hooks' other surfaces, each row naming `BILLING` in the
    driver's repository: a mirrored copy in the collection `MANUAL` whose list names the
    person and the second reader, both of whom read it with `loom_search` from sign-ins of
    their own (`copy`, a word only its text holds); the person's row written from that
    sign-in after the search, and so kept in their own scope (`kept`); the row the second
    reader wrote from theirs after its search asking `labelled` (`labelled`); a row the
    person wrote from a sign-in that read nothing (`shared`), the workstream brief saved
    from it (`brief`, its `name`) and the decision another such sign-in recorded in a run of
    the driver's repository and branch (`decision`, its `key` and `run`). Each row's `word`,
    which only its value holds, and answer; the token of the sign-in that wrote `shared`
    (`fresh`) and the numbers of pull requests no session has edited (`prs`). The decision
    the person's sign-in that read the copy records in that run, naming `BILLING`
    (`drawn_decision`, its `word` and the refusal's status and reason), the correction that
    sign-in gives in two sessions (`drawn_correction`, its `word` and the captures' answers)
    and the one sign-ins that read nothing give in two, an offer to the person (`offered`,
    the word only it holds). `MANUAL`'s `recall_per_item` and `bulk_per_item` are then
    `off`."""
    from server.code.domain.index.remote import repo_tag
    from server.knowledge.domain.access_list import AccessList

    org, tag = world["org"], uuid.uuid4().hex[:8]
    curator, on_manual = _collection(world, MANUAL)
    marker = uuid.uuid4().hex
    text = f"the manual page {marker} names the billing rate of the vault"
    copy = AccessList(owner=world["person"], emails=(f"{world['other']}@example.com",))
    _in_process.run(lambda: _mirrored_copy.install(org, MANUAL, text, copy, embed=text))
    # A sign-in's writes carry every item it read within the window: the module's tokens
    # do not read this copy, so the rows they write stay as the other cases expect.
    person, other = (_sign_in(org, world[who]) for who in ("person", "other"))
    with httpx.Client(base_url=world["url"], timeout=60, trust_env=False) as c:
        for token in (person, other):
            assert _search(c, token, text, MANUAL)["structuredContent"]["mirrored"] is True
    fresh = _sign_in(org, world["person"], (NOTES,))

    def row(name: str, token: str, **asked: Any) -> dict[str, Any]:
        word = f"{name}{tag}"
        sent = {
            "memory_key": f"billing-{name}-{tag}",
            "value": f"The billing rate note {word} applies to {BILLING}.",
            "files": [BILLING],
            "tags": [repo_tag(ORIGIN)],
            "wait_for_verdict": True,
            **asked,
        }
        return {"word": word, "answer": _write(world, "memory.set", sent, token)}

    out = {
        "copy": marker,
        "kept": row("kept", person),
        "labelled": row("labelled", other, per_item_outcome="labelled"),
        "shared": row("shared", fresh),
    }
    name, word = f"ledger-{tag}", f"brief{tag}"
    goal = f"Move the billing rate {word} into the ledger."
    saved = {
        "brief_key": f"work/{name}",
        "repo": REPO,
        "branch": BRANCH,
        "sections": {"goal": goal},
    }
    _write(world, "session.brief_save", saved, fresh)
    begun = {"goal": "Round the billing rate.", "repo": ORIGIN, "branch": BRANCH}
    run = _write(world, "run.begin", begun, fresh)["run_id"]
    decided = f"decision{tag}"
    asked = {
        "run_id": run,
        "category": "billing",
        "scenario": "How the billing module rounds the rate",
        "reasoning": "Invoices show whole cents.",
        "outcome": f"Round the billing rate {decided} to whole cents",
        "files": [BILLING],
        "tags": [repo_tag(ORIGIN)],
    }
    # From a sign-in of its own: an answer whose handler noted no row counts as a read of
    # every row the writer may read there, the kept one included, so a later write carries
    # its items.
    recorded = _write(world, "decision.record", asked, _sign_in(org, world["person"], (NOTES,)))
    # A decision of the sign-in that read the copy, drawn from it: refused.
    drawn = f"drawndecision{tag}"
    refund = {"scenario": "How the billing module rounds a refund", "outcome": f"Round {drawn} up"}
    refused = _refused(world, "decision.record", {**asked, **refund}, person)
    # A correction given in two sessions by the sign-in that read the copy, and one given in
    # a session of each of two that read nothing (a capture's answer counts as a read, as the
    # decision's does): an offer to the person of the second alone.
    drawn_fix, plain_fix = f"drawnfix{tag}", f"plainfix{tag}"
    drawn_captures = _captured(world, drawn_fix, person, person)
    _captured(world, plain_fix, *(_sign_in(org, world["person"], (NOTES,)) for _ in range(2)))

    def offered_twice() -> bool:
        body = {"org": org, "namespace": NOTES, "offers_only": True}
        offers = _call(world, "memory.user_corrections.list", body, fresh)["offers"]
        return any(plain_fix in o["instruction"] and o["n"] == 2 for o in offers)

    wait_until(offered_twice, max_wait=60, description="an offer of the correction")
    acl_change_adopted()  # the writes' label sets, new to every other server process
    _limits_off(world, curator, on_manual)
    return out | {
        "brief": {"name": name, "word": word},
        "decision": {"key": recorded["memory_key"], "word": decided, "run": run},
        "drawn_decision": {"word": drawn, "refused": refused},
        "drawn_correction": {"word": drawn_fix, "captures": drawn_captures},
        "offered": plain_fix,
        "fresh": fresh,
        "prs": itertools.count(1),
    }


def _pr_of_its_own(world: dict[str, Any], surfaces: dict[str, Any]) -> int:
    """A pull request of the driver's repository that no session has edited, linked to the
    run of the decision `surfaces` holds: the runs its block reads are that run and the
    run of the session that edits it."""
    pr: int = next(surfaces["prs"])
    link = {"org": world["org"], "namespace": NOTES, "run_id": surfaces["decision"]["run"]}
    linked = _call(world, "run.progress", {**link, "pr_number": pr}, surfaces["fresh"])
    assert not linked.get("skipped"), linked
    return pr


def test_the_rows_the_hooks_other_reads_are_held_to_are_kept_labelled_and_shared(
    world: dict[str, Any], surfaces: dict[str, Any]
) -> None:
    """Fails when the person's row written after the search of `MANUAL`'s copy is not kept
    in their own scope, the second reader's row written asking `labelled` is not stored for
    the readers the copy's list admits, the row the person wrote from a sign-in that read
    nothing is answered as kept or withheld, or the decision the sign-in that read the copy
    records is not refused 422 `derived_from_mirror`: a decision is served to every reader
    of `notes` and rendered into pull requests, and its record carries no item; or when a
    capture of that sign-in's does not answer that it recorded no user correction."""
    assert _kept_for(world, surfaces["kept"]["answer"]), surfaces["kept"]
    labelled = surfaces["labelled"]["answer"]
    stored = (labelled.get("withheld"), labelled.get("withheld_from_readers"))
    assert stored == (None, 1), labelled
    assert surfaces["shared"]["answer"].get("withheld") is None, surfaces["shared"]
    assert surfaces["drawn_decision"]["refused"] == (422, "derived_from_mirror"), surfaces
    for capture in surfaces["drawn_correction"]["captures"]:
        said = capture.get("degraded", [])
        assert any(d.startswith("user_corrections: projection_skipped") for d in said), capture


@pytest.mark.parametrize("peritem", ["own", "false", "true"])
@pytest.mark.parametrize("plugin", ["claude-code", "codex"])
def test_the_hooks_other_reads_follow_the_setting_and_serve_the_kept_row_at_most(
    world: dict[str, Any], surfaces: dict[str, Any], plugin: str, peritem: str, tmp_path: Path
) -> None:
    """Fails when a read the hooks make on their own in a session that edits a pull request
    of its own (the file edit's `memory.for_file`, the brief switch's `session.brief_get`,
    the session start's `memory.user_corrections.list` and `memory.instructions_plan`, the
    `gh pr edit` offer's `decision.pr_block`, and every other content read) names another
    `include_per_item` than the setting or no `X-Loom-Read` mark, or the server refuses
    one; when one of those reads serves the copy or the labelled row, serves the kept row
    at `false` or, as a rendered block, at all; when one serves the words of the decision
    drawn from the copy, which `decision.record` refused, or of the correction of the
    sign-in that read the copy, which its captures did not record; when the file read leaves out
    the row or the decision every reader gets, the brief switch the brief it switches to,
    or the PR offer's block the decision of the run linked to the PR; when the correction
    offers leave out the correction of the sign-ins that read nothing, at any value; when
    capture review counts what waits in `notes`,
    which is not the token's own namespace, with a `memory.proposals`; when a prompt at `own`
    or `false` says that Loom keeps nothing; or when, at `true`, the start pack serves the
    labelled row or does not name the recall limit of `MANUAL`, or the hooks send anything
    but the run's mark from the first prompt on, so that the start's reads alone are held to
    the rest."""
    from server.core.per_item_scope import CensusClass
    from server.operations.content import CENSUS

    work = (surfaces["brief"]["name"],)
    pr = _pr_of_its_own(world, surfaces)
    session = _session(world, plugin, NOTES, tmp_path, peritem, surfaces=True, work=work, pr=pr)
    reads = [r for r in session["requests"] if _op(r) in SURFACES]
    if peritem == "true":
        packs = _flagged_at_its_start(session)
        _name_the_recall_limit(packs)
        assert not _served(packs, surfaces["labelled"]["word"]), packs
        assert "memory.user_corrections.list" in {_op(r) for r in reads}, session["requests"]
    else:
        _packs(session["requests"], peritem)
        # Capture review counts what waits only in the token's own namespace, which `notes`
        # is not.
        assert {_op(r) for r in reads} == SURFACES - {"memory.proposals"}, [_op(r) for r in reads]
        assert not any(_said(printed) for printed in session["prompts"]), session["prompts"]
    kept = {"kept"} if peritem != "false" else set()
    decision = surfaces["decision"]
    for r in reads:
        op, answer = _op(r), r.get("answer") or ""
        named = {name for name in ROWS if surfaces[name]["word"] in answer}
        rendered = CENSUS[op] is CensusClass.RENDERED
        assert named <= (set() if rendered else kept), f"{op}: {named} {answer[:600]}"
        drawn = (surfaces["drawn_decision"]["word"], surfaces["drawn_correction"]["word"])
        for word in (surfaces["copy"], *drawn):
            assert word not in answer, f"{op}: {answer[:600]}"
        if op == "memory.for_file":
            every = (surfaces["shared"]["word"], decision["word"])
            assert all(word in answer for word in every), answer[:600]
        elif op == "session.brief_get":
            got = json.loads(answer)
            assert got.get("found") and surfaces["brief"]["word"] in answer, got
        elif op == "decision.pr_block":
            shown = [d["key"] for d in json.loads(answer).get("decisions", [])]
            assert decision["key"] in shown, answer[:600]
        elif op == "memory.user_corrections.list":
            offered = [o["instruction"] for o in json.loads(answer).get("offers", [])]
            assert any(surfaces["offered"] in said for said in offered), answer[:600]


@pytest.fixture(scope="module")
def own_places(world: dict[str, Any]) -> dict[str, Any]:
    """For each plugin and `automatic_per_item` value, a namespace of the person's own
    (`personal-<slug>`, its owner the person), which the person writes and `kim-<person>`,
    a reader the copy's list leaves out, views (`places`, by plugin and value). Each holds
    one capture waiting for the person's review, stored as a session's capture is
    (`memory.set` with `proposed`, a session and a `conversation:` trace), written by a
    sign-in of theirs that read nothing (`key`, the same in every place). `refused`: by
    place, the status and reason of the same write by a sign-in of theirs that read the
    copy. `token`: a sign-in of the person's that claims every place and the copy's
    namespace and read nothing, for the sessions that review them."""
    from server.core.ch import get_client
    from server.core.datetimes import naive_utc_now

    org, person, tag = world["org"], world["person"], uuid.uuid4().hex[:8]
    places = {
        (plugin, peritem): f"personal-{person}-{plugin}-{peritem}-{tag}"
        for plugin in ("claude-code", "codex")
        for peritem in SENT
    }
    names = tuple(places.values())
    now = naive_utc_now()
    owned = {"org": org, "owner_email": person, "contact_email": "", "password_hash": ""}
    owned |= {"description": "", "tags": [], "active": True, "visibility": "private"}
    owned |= {"created_at": now, "updated_at": now}
    readers = [
        {**grant_row(org, n, who, role), "revoked_at": None}
        for n in names
        for who, role in ((person, "writer"), (f"kim-{person}", "viewer"))
    ]

    async def own() -> None:
        # Stored as a server stores a registration: the servers have read this org already.
        ch = get_client()
        await register_rows(ch, [{**owned, "namespace": n} for n in names])
        await grant_rows(ch, readers)

    _in_process.run(own)
    acl_change_adopted()
    drawn, control = _sign_in(org, person, (*names, ARCHIVE)), _sign_in(org, person, names)
    with httpx.Client(base_url=world["url"], timeout=60, trust_env=False) as c:
        assert _search(c, drawn, world["text"], ARCHIVE)["structuredContent"]["mirrored"] is True
    key = f"capture-control-{tag}"

    def capture(namespace: str, name: str) -> dict[str, Any]:
        sid = f"{name}-{uuid.uuid4().hex[:8]}"
        return {
            "org": org,
            "namespace": namespace,
            "agent": "claude-code",
            "memory_key": f"capture-{name}-{tag}",
            "value": f"The {name} capture {tag} waits for review.",
            "proposed": True,
            "session_id": sid,
            "source_trace": f"conversation:{sid}",
            "tags": ["source:claude-code"],
            "wait_for_verdict": True,
        }

    refused = {n: _refused(world, "memory.set", capture(n, "drawn"), drawn) for n in names}
    for n in names:
        wrote = _call(world, "memory.set", capture(n, "control"), control)
        assert (wrote["status"], wrote.get("withheld")) == ("proposed", None), wrote
    token = _sign_in(org, person, (*names, ARCHIVE))
    return {"places": places, "refused": refused, "key": key, "token": token}


@pytest.mark.parametrize("peritem", ["own", "false", "true"])
@pytest.mark.parametrize("plugin", ["claude-code", "codex"])
def test_capture_reviews_count_names_the_setting_and_counts_what_waits(
    world: dict[str, Any], own_places: dict[str, Any], plugin: str, peritem: str, tmp_path: Path
) -> None:
    """Fails when the capture of the person's sign-in that read the copy is not refused 403
    `review_required`: it would be kept apart from the namespace, where no reviewer reads
    it; or when a session under LOOM_CAPTURE_REVIEW in the person's own namespace sends its
    start's count of what waits for review (a count-only `memory.proposals` of `mine`)
    without the setting as `include_per_item` or without the `X-Loom-Read` mark, when the
    server does not take it, or when it, or a listing at that value, holds anything but the
    capture of the sign-in that read nothing."""
    place = own_places["places"][(plugin, peritem)]
    assert own_places["refused"][place] == (403, "review_required"), own_places["refused"]
    listing = {"org": world["org"], "namespace": place, "mine": True}
    listing["include_per_item"] = SENT[peritem]
    listed = _call(world, "memory.proposals", listing, own_places["token"])["proposals"]
    assert [p["memory_key"] for p in listed] == [own_places["key"]], listed
    session = _session(
        world,
        plugin,
        ARCHIVE,
        tmp_path,
        peritem,
        review=True,
        token=own_places["token"],
        namespace=place,
    )
    [count] = [
        r
        for r in session["requests"]
        if _op(r) == "memory.proposals" and json.loads(r["body"]).get("count_only")
    ]
    asked = json.loads(count["body"])
    sent = (asked.get("mine"), asked.get("include_per_item"), count["read"])
    assert sent == (True, SENT[peritem], "automatic"), (asked, count["read"])
    assert count.get("status") == 200, count
    answer = json.loads(count["answer"])
    assert "include_per_item" not in answer.get("ignored_args", []), answer
    assert answer["total"] == 1, answer


class _Live(NamedTuple):
    """A live row of a key: its identity, its content hash and whether its label is a kept
    one."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    sha: str
    kept: bool


def _versions(world: dict[str, Any], key: str) -> list[_Live]:
    """The live rows of `key` in the org, each once, sorted."""
    from server.core.label_scope import holds_kept

    sql = (
        "SELECT namespace, agent, user_id, session_id, toString(content_sha256),"
        " input_namespaces"
        " FROM loom.memory FINAL"
        " WHERE org = {org:String} AND memory_key = {key:String} AND tombstoned_at IS NULL"
        " SETTINGS select_sequential_consistency = 1"
    )
    with closing(ch_client_from_env()) as ch:
        rows = ch.query(sql, parameters={"org": world["org"], "key": key}).result_rows
    return sorted(
        _Live(ns, agent, user, session, sha, holds_kept(entries))
        for ns, agent, user, session, sha, entries in rows
    )


def test_past_the_window_a_flushers_row_and_its_revision_are_every_readers_beside_the_kept_one(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """Fails when the person's write of a checkout's conventions key within the window, as
    the previous release's clients send it, is not kept in their own scope, or a read that
    names no `include_per_item`, as they send it, does not return that kept row; when the
    session at `false` of a sign-in of the person's that read nothing reads any row of the
    key; when its flusher's first row (`if_match_sha256: "absent"`) is refused, kept or not
    served to another reader of `notes`; when the next such session does not read that row,
    its flusher's compare-and-set does not name it, is refused or kept, or its row is not
    what another reader and the person read next; or when the kept row is removed, changed
    or joined by any row but the shared one."""
    from server.code.domain.index.remote import repo_tag
    from server.core.naming import shadow_of

    org, person = world["org"], world["person"]
    key = f"{repo_tag(LATE_ORIGIN)}/command-flags/shell"
    asked = {
        "memory_key": key,
        "value": "Sessions here add --strict to mypy.",
        "wait_for_verdict": True,
    }
    kept = _write(world, "memory.set", asked)
    assert _kept_for(world, kept), kept
    acl_change_adopted()  # the write's label set, new to every other server process
    get = {"org": org, "namespace": NOTES, "agent": "claude-code", "memory_key": key}

    def current(token: str, **more: Any) -> str | None:
        got = _call(world, "memory.get", {**get, **more}, token)
        return str(got["content_sha256"]) if got.get("found") else None

    kim = _sign_in(org, f"kim-{person}", (NOTES,), "viewer")
    assert (current(world["token"]), current(kim)) == (kept["content_sha256"], None)
    [held] = _versions(world, key)
    assert (held.namespace, held.user_id, held.kept) == (shadow_of(NOTES), person, True), held
    late = _sign_in(org, person)

    def beside_the_kept_row(sha: str) -> None:
        """Fails unless the key's live rows are the kept row as it was and one row of `sha`
        for every reader of `notes`."""
        rows = _versions(world, key)
        assert [row for row in rows if row.kept] == [held], rows
        shared = [(row.namespace, row.user_id, row.sha) for row in rows if not row.kept]
        assert shared == [(NOTES, "-", sha)], rows

    def flushed(step: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """The conventions read, the flusher's write and its answer of a session of `late`."""
        session = _session(
            world,
            "claude-code",
            NOTES,
            tmp_path / step,
            "false",
            prompt=BUG_REPORT,
            flush=True,
            origin=LATE_ORIGIN,
            token=late,
        )
        [read, write] = [
            r
            for r in session["requests"]
            if _op(r) in {"memory.get", "memory.set"}
            and json.loads(r["body"]).get("memory_key") == key
        ]
        assert (_op(read), _op(write), write.get("status")) == ("memory.get", "memory.set", 200)
        return json.loads(read["answer"]), json.loads(write["body"]), json.loads(write["answer"])

    read, sent, first = flushed("first")
    assert read.get("found") is False, read
    assert (sent.get("if_match_sha256"), first.get("withheld")) == ("absent", None), (sent, first)
    sha = first["content_sha256"]
    assert current(kim) == sha
    beside_the_kept_row(sha)
    read, sent, second = flushed("second")
    assert read.get("content_sha256") == sha, read
    assert (sent.get("if_match_sha256"), second.get("withheld")) == (sha, None), (sent, second)
    revised = second["content_sha256"]
    assert revised != sha
    assert (current(kim), current(world["token"], include_per_item="own")) == (revised, revised)
    beside_the_kept_row(revised)


@pytest.fixture(scope="module")
def released(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An `integrations/` folder holding the two plugin folders of the release
    `tests/fixtures/previous_release.json` names by its tag, and nothing else of its tree.
    Where this checkout lacks the tag, its commit alone is fetched into a repository of its
    own, so the checkout gains no ref, object or shallow boundary. A fetch that fails fails
    the case in CI, which runs it, and skips it elsewhere."""
    tag = json.loads(PREVIOUS_RELEASE.read_text())["tag"]
    ref = f"refs/tags/{tag}"

    def git(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=300)

    repo = ROOT
    if git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode:
        origin = git("remote", "get-url", "origin").stdout.decode().strip()
        repo = tmp_path_factory.mktemp("release-repository")
        git("init", "-q", "--bare", cwd=repo)
        fetched = git("fetch", "-q", "--no-tags", "--depth", "1", origin, ref, cwd=repo)
        if fetched.returncode:
            # Not the origin's URL, which can carry a credential.
            said = f"{tag} cannot be fetched from origin: {fetched.stderr.decode()[-300:]}"
            if os.environ.get("CI"):
                pytest.fail(said)
            pytest.skip(said)
        ref = "FETCH_HEAD"
    paths = ["integrations/claude-code-plugin", "integrations/codex-plugin"]
    archive = git("archive", "--format=tar", ref, *paths, cwd=repo)
    assert archive.returncode == 0, archive.stderr.decode()[-2000:]
    out = tmp_path_factory.mktemp("released")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(out, filter="data")
    return out / "integrations"


@pytest.mark.parametrize("plugin", ["claude-code", "codex"])
def test_the_previous_releases_plugins_serve_no_labelled_row_and_their_writes_are_kept(
    world: dict[str, Any],
    surfaces: dict[str, Any],
    released: Path,
    plugin: str,
    tmp_path: Path,
) -> None:
    """Fails when, in the same session as this tree's plugins play, a content read of the
    previous release's plugins names `include_per_item` or the server refuses it; when
    their file read leaves out the row or the decision every reader gets; when one of their
    recall reads or rendered blocks serves a row kept in the person's own scope, a labelled
    row or the copy; when another of their reads serves any of them but the kept rows; or
    when a memory their hooks write is not answered 200 and kept in the person's scope, or a
    working-memory note of theirs, which names no user, is not refused 422
    `person_entry_user`."""
    from server.core.per_item_scope import CensusClass
    from server.operations.content import CENSUS

    work = (surfaces["brief"]["name"],)
    session = _session(
        world, plugin, NOTES, tmp_path, None, surfaces=True, work=work, root=released
    )
    requests = session["requests"]
    reads = [r for r in requests if _op(r) in CENSUS]
    for r in reads:
        assert "include_per_item" not in json.loads(r["body"] or "{}"), _op(r)
        _taken(r)
    answered = [r for r in reads if r.get("status") == 200]
    ops = {_op(r) for r in answered}
    assert {"context.pack", "memory.for_file"} <= ops, ops
    kept = (world["kept"]["key"], surfaces["kept"]["word"])
    others = (world["labelled"]["key"], surfaces["labelled"]["word"], surfaces["copy"])
    for r in answered:
        op, answer = _op(r), r.get("answer") or ""
        # A recall read that names no `include_per_item` serves none of these rows, and a
        # rendered block none at all: this release sends no rendered block, a later tag can.
        allowed = set() if CENSUS[op] in {CensusClass.RECALL, CensusClass.RENDERED} else set(kept)
        served = [word for word in (*kept, *others) if word in answer]
        assert set(served) <= allowed, f"{op}: {served} {answer[:600]}"
        if op == "memory.for_file":
            every = (surfaces["shared"]["word"], surfaces["decision"]["word"])
            assert all(word in answer for word in every), answer[:600]
    writes = [r for r in requests if _op(r) in HOOK_WRITES]
    assert writes, [_op(r) for r in requests]
    for r in writes:
        answer = json.loads(r["answer"])
        if _op(r) == "working_memory.set":
            refused = (r.get("status"), answer["detail"].get("reason"))
            assert refused == (422, "person_entry_user"), answer
            continue
        assert r.get("status") == 200, f"{_op(r)}: {r.get('status')} {answer}"
        assert _kept_for(world, answer), f"{_op(r)}: {answer}"
