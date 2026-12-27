"""Two journeys through the label rules, each run in order in one test against the server
under test (LOOM_BASE_URL), which requires sign-in: each step asserts what its surface
shows, and the test ends on the journey's outcome.

A workflow bot imports the memory store another system exported, then writes at the end
of a run what that run read, and a later run recalls both, each once and inside the
pack's data fence: the import holds back the credential the export carried, a replayed
write stores one row, and a write that declares nothing after reading nothing is refused.
A run that reads for a person writes a note only a run continuing it for that person
reads back: a read for the person's group and a read for no audience do not return it.

An engineer's own coding agent works on the `coding+context` listing
(`_coding_context_session`): it reads the two namespaces its token names and the
repository the engineer joined, counts the third namespace unread without naming it,
answers for the restricted repository as for a name nobody registered, and its plugin's
hooks write a note labelled with what the session read and a rule a teammate reads.

Skips without LOOM_CH_HOST and on a server that does not require sign-in; the coding
session also skips without node and git on PATH and under the Postgres authority, whose
working-memory head the ClickHouse read of the stored note does not reach. The plugin's
hooks declare no session protection, so the coding session is marked `undeclared` and runs
before any mirror is made on its database (`_session_protection`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from server.core.naming import shadow_of, target_of
from tests.integration._audience_world import person_accounts, scim_group, without_request_id
from tests.integration._coding_context_session import TOOLSET, Reach, Session, agent_token
from tests.integration._coding_context_session import reach as reach  # the fixture
from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, ch_target, unique_org
from tests.integration.label_world import assert_derivation_required
from tests.integration.test_memory_import_cli import _VECTORS, _column, _key, _value

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs"
AGENT = "workflow"
# The export: distinct rows, one of them a credential, then two of them again.
DISTINCT = 448
SECRET_ROW = 7
OLDEST = "2025-01-01T08:00:00Z"
# The person a run of the workflow reads and writes for.
PERSON = "p1"
# A section's tag around its body fenced as data (`<<data <section> <nonce>>>`): the
# section's name, the nonce and the body.
_FENCED = re.compile(r"<(\w+)>\n<<data \1 ([0-9a-f]{8})>>\n(.*?)\n<</data \2>>\n</\1>", re.S)
# What the engineer's agent reads in R, and the rule the engineer saves at the end.
READ_KEY = "release-train"
SAID = "Release notes go out with every train"


def _post(url: str, token: str, op: str, body: dict[str, Any], **headers: str) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}", **headers},
        timeout=120.0,
        trust_env=False,
    )


def _ok(url: str, token: str, op: str, body: dict[str, Any], **headers: str) -> dict[str, Any]:
    r = _post(url, token, op, body, **headers)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    out: dict[str, Any] = r.json()
    return out


def _requires_sign_in(url: str) -> None:
    ch_target()  # skips without LOOM_CH_HOST
    if not auth_on_sync(url):
        pytest.skip("needs a server that requires sign-in (LOOM_AUTH_REQUIRED=true)")


# ---- a workflow imports its memory store, writes at run end, and recalls both ----


def _export(secret: str) -> list[dict[str, Any]]:
    """The exported store: each row episodic, dated by its source, traced to it and
    declared from outside Loom; one row holds a credential, and two are repeated."""
    rows = [
        {
            "value": _value(i),
            "tags": ["episodic"],
            "valid_at": f"2025-{i % 12 + 1:02d}-{i % 28 + 1:02d}T08:00:00Z",
            "source_trace": f"export:{i}",
            "labels": [],
        }
        for i in range(DISTINCT)
    ]
    rows[SECRET_ROW]["value"] = secret
    return [*rows, rows[0], rows[1]]


def _import(org: str, namespace: str, path: Path, *args: str) -> list[str]:
    head = [sys.executable, "-m", "loom", "memory", "import", "--org", org]
    return [*head, "--namespace", namespace, "--agent", AGENT, "--file", str(path), *args]


def _import_env(url: str, token: str, home: Path) -> dict[str, str]:
    """The command's environment: the SDK from this checkout, the server under test, the
    bot's token, and an empty home so no stored session is read."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "PYTHONPATH": str(ROOT / "sdk" / "python"),
        "LOOM_BASE_URL": url,
        "LOOM_API_KEY": token,
    }


def _run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=600, check=False)


def _keys(answer: dict[str, Any]) -> list[str]:
    return [str(h.get("memory_key")) for h in answer.get("results", [])]


def _count(ch_client: Any, org: str, namespace: str, where: str = "", **params: Any) -> int:
    rows = ch_client.query(
        "SELECT count() FROM loom.memory WHERE org = {o:String} AND namespace = {n:String}" + where,
        parameters={"o": org, "n": namespace, **params},
    ).result_rows
    return int(rows[0][0])


def _replayed_write(
    url: str, org: str, namespace: str, token: str, body: dict[str, Any]
) -> tuple[Any, Any]:
    """`body` sent to memory.set twice under one idempotency key, as a client resends a
    write whose answer it lost: the two `CallResult`s."""
    from loom import SyncAgent

    key = f"run-end-{uuid.uuid4().hex}"
    with SyncAgent(org, namespace, AGENT, base_url=url, api_key=token, auto_run=False) as bot:
        first = bot.call_with_meta("memory.set", body, idempotency_key=key)
        again = bot.call_with_meta("memory.set", body, idempotency_key=key)
    return first, again


def test_a_workflow_imports_its_memory_store_writes_at_run_end_and_recalls_both(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any, tmp_path: Path
) -> None:
    url = control_plane_url
    _requires_sign_in(url)
    org, w = unique_org("journey-import"), f"work-{uuid.uuid4().hex[:6]}"
    person_accounts(ch_client, org, PERSON)
    subject = f"sa:x-{uuid.uuid4().hex[:6]}"

    def bot_token() -> str:
        """A token of bot x, writer of its working namespace, that has read nothing yet."""
        return mint_test_token(
            org=org, namespaces=[w], roles=["writer"], subject=subject, ttl_seconds=1800
        )

    x = bot_token()
    case = next(c for c in _VECTORS["cases"] if c["id"] == "credentialed_url_db")
    secret = "".join(case["parts"])
    rows = _export(secret)
    path = tmp_path / "export.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    env = _import_env(url, x, tmp_path)

    # Step 1: the dry run counts the export and writes nothing; the import, killed past its
    # first batch and resumed, stores each kept row once and holds the credential back.
    dry = _run(_import(org, w, path, "--dry-run", "--json"), env)
    assert dry.returncode == 0, dry.stderr
    doc = json.loads(dry.stdout)
    assert (doc["dry_run"], doc["rows"], doc["duplicates"], doc["secret_lines"]) == (
        True,
        DISTINCT + 2,
        2,
        [SECRET_ROW + 1],
    ), doc
    assert secret not in dry.stdout + dry.stderr
    assert _count(ch_client, org, w) == 0

    checkpoint = Path(f"{path}.loom-import.json")
    proc = subprocess.Popen(
        _import(org, w, path), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    deadline = time.monotonic() + 300
    while proc.poll() is None and time.monotonic() < deadline:
        if checkpoint.exists() and json.loads(checkpoint.read_text())["next_batch"] >= 1:
            break
        time.sleep(0.02)
    assert proc.poll() is None, "the import ended before it could be killed"
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=30)
    done = _run(_import(org, w, path, "--resume", "--json"), env)
    # Exit 1 for the held row alone: the import is complete, and a field the server did not
    # apply (`labels` among them) would have stopped it short of that.
    assert done.returncode == 1, done.stderr
    resumed = json.loads(done.stdout)
    assert (resumed["complete"], resumed["secret_lines"]) == (True, [SECRET_ROW + 1]), resumed
    totals = resumed["totals"]
    assert totals["refused"] == 0 and totals["written"] + totals["skipped"] == DISTINCT - 1
    stored = ch_client.query(
        "SELECT count(), uniqExact(memory_key) FROM loom.memory "
        "WHERE org = {o:String} AND namespace = {n:String} AND agent = {a:String}",
        parameters={"o": org, "n": w, "a": AGENT},
    ).result_rows
    assert tuple(stored[0]) == (DISTINCT - 1, DISTINCT - 1)
    sample = {r["source_trace"]: r for r in rows[: DISTINCT : DISTINCT // 16]}
    dated = ch_client.query(
        "SELECT source_trace, toString(valid_at, 'UTC') FROM loom.memory FINAL "
        "WHERE org = {o:String} AND namespace = {n:String} AND source_trace IN {t:Array(String)}",
        parameters={"o": org, "n": w, "t": list(sample)},
    ).result_rows
    assert dict(dated) == {trace: _column(r["valid_at"]) for trace, r in sample.items()}

    # Step 3: a run reads the store and writes what it read, sent twice as after a lost
    # answer: one row, labelled, and the second answer is the first replayed.
    scope = {"org": org, "namespace": w, "agent": AGENT}
    run = str(_ok(url, x, "run.begin", {**scope, "goal": "recap the week"})["run_id"])
    word = rows[3]["value"].split()[0]

    def searched(
        run_id: str, headers: dict[str, str] | None = None, **more: Any
    ) -> dict[str, Any] | None:
        body = {**scope, "query": word, "search_mode": "lexical", "top_k": 20, **more}
        out = _ok(url, x, "memory.search", body, **{"X-Loom-Run-Id": run_id, **(headers or {})})
        return out if out.get("results") else None

    assert wait_until(lambda: searched(run), max_wait=60.0, description="the imported rows")
    recap = f"Recap: {word} came up most."
    write = {"memory_key": "recap/week", "value": recap, "tags": ["episodic"]}
    first, again = _replayed_write(url, org, w, x, {**write, "derived_from_run": run})
    assert first.data["label_checked"] is True and not first.replayed, first.data
    assert again.replayed and again.data["memory_id"] == first.data["memory_id"], again.data
    assert _count(ch_client, org, w, " AND memory_key = {k:String}", k="recap/week") == 1
    # Such a write from a token that read nothing, under no run and with no `labels`.
    again_said = {"memory_key": "recap/2", "value": f"Recap: {word} again."}
    refused = _post(url, bot_token(), "memory.set", {**scope, **write, **again_said})
    assert_derivation_required(refused)
    assert _count(ch_client, org, w, " AND memory_key = {k:String}", k="recap/2") == 0

    # Step 4: a new run recalls the imported memories and the new one, each once.
    later = str(_ok(url, x, "run.begin", {**scope, "goal": "plan the next week"})["run_id"])

    def recalled() -> dict[str, Any] | None:
        out = searched(later, tags=["episodic"], since=OLDEST)
        return out if out and "recap/week" in _keys(out) else None

    found = wait_until(recalled, max_wait=60.0, description="the recap among the recalled")
    assert found is not None
    keys = _keys(found)
    assert len(keys) == len(set(keys)) and any(k != "recap/week" for k in keys), keys
    pack = _ok(url, x, "context.pack", {**scope, "query": word}, **{"X-Loom-Run-Id": later})
    packed = json.dumps(pack)
    assert recap in packed, pack.get("partial_reason")
    kept = [r["value"] for r in rows[:DISTINCT] if r["value"] != secret]
    assert any(value in packed for value in kept)
    # The pack cites each memory of w once, the recap and imported ones among them; a
    # section that holds an imported memory holds text copied from outside Loom, and its
    # body, the recap's line with it, sits inside the section's data fence.
    meta = pack["section_meta"]
    cited = [c for m in meta.values() for c in m.get("citations") or [] if c.startswith("memory:")]
    assert len(cited) == len(set(cited)) and f"memory:{w}/recap/week" in cited, cited
    imported = {f"memory:{w}/{_key(value)}" for value in kept}
    held = [name for name, m in meta.items() if imported & set(m.get("citations") or [])]
    assert held and all(meta[name].get("copied") is True for name in held), meta
    fenced = {m[1]: m[3] for m in _FENCED.finditer(pack["rendered"])}
    assert set(held) <= set(fenced), (held, list(fenced))
    inside = "".join(fenced[name] for name in held)
    assert recap in inside and any(value in inside for value in kept), inside[:600]

    # Step 5: the credential is in neither answer, and no stored value of w holds it.
    for answer in (json.dumps(found), packed):
        assert not any(s in answer for s in case["secret"])
    where = " AND multiSearchAny(value, {s:Array(String)})"
    assert _count(ch_client, org, w, where, s=list(case["secret"])) == 0

    # Step 6: a run reads w under the audience of the person p1, who reads w, and writes a
    # note its read labels with the person entry; a run that continues it reads the note
    # back for p1, and a read for the group G, whose one member is p1, and a read of w for
    # no audience answer as for a note never written. The note is a document: a read for
    # an audience serves shared memories alone, never a row of one user.
    admin = mint_test_token(org=org, namespaces=[w], roles=["admin"], subject="sa:journey-ops")
    viewer = {"org": org, "namespace": w, "subject": PERSON, "role": "viewer"}
    _ok(url, admin, "grants.create", viewer)
    acl_change_adopted()
    group = f"g{uuid.uuid4().hex[:6]}"
    idp = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject="journey-idp")
    scim_group(url, idp, group, PERSON)
    for_p1 = {"X-Loom-Audience": f"user:{PERSON}"}
    stage = str(_ok(url, x, "run.begin", {**scope, "goal": "brief p1"}, **for_p1)["run_id"])
    read = wait_until(
        lambda: searched(stage, headers=for_p1), max_wait=60.0, description="w read for p1"
    )
    assert read["audience"] == f"user:{PERSON}", read
    at = {"org": org, "namespace": w}
    doc = f"notes/{PERSON}-{uuid.uuid4().hex[:6]}.md"
    never = f"notes/never-{uuid.uuid4().hex[:6]}.md"
    note = {**at, "source_uri": doc, "content": f"# For {PERSON}\n\n{recap}\n"}
    wrote = _ok(url, x, "knowledge.upsert", note, **{"X-Loom-Run-Id": stage})
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (
        True,
        [f"user:{PERSON}/{subject}"],
    ), wrote
    begun = {**scope, "goal": "follow up for p1", "parent_run": stage}
    follow = _ok(url, x, "run.begin", begun, **for_p1)
    assert follow["parent_run"] == stage, follow

    def listed(**headers: str) -> set[str]:
        return {d["source_uri"] for d in _ok(url, x, "knowledge.list", at, **headers)["rows"]}

    for_follow = {"X-Loom-Run-Id": str(follow["run_id"]), **for_p1}
    wait_until(lambda: doc in listed(**for_follow), max_wait=60.0, description="the note")
    assert doc not in listed()
    for audience in ({"X-Loom-Audience": f"group:{group}"}, {}):
        held_note = _post(url, x, "knowledge.get", {**at, "source_uri": doc}, **audience)
        missing = _post(url, x, "knowledge.get", {**at, "source_uri": never}, **audience)
        assert held_note.status_code == missing.status_code, held_note.text[:300]
        assert recap not in held_note.text, held_note.text[:300]
        seen = json.dumps(without_request_id(held_note)).replace(doc, never)
        assert seen == json.dumps(without_request_id(missing)), (seen, missing.text[:300])
    # Outcome: the imported and the new memories return deduplicated and fenced, dated as
    # the export dated them, the import screened the credential out, and a note for p1 is
    # read back for p1 alone.


# ---- an engineer's coding agent reads and writes within the engineer's own grants ----


def _session(url: str, org: str, token: str, home: str, read: str, tmp: Path) -> dict[str, Any]:
    """The plugin's `labels` session under Claude Code on the `coding+context` listing with
    `token`: its hooks write to `home`, the agent reads READ_KEY of `read` through its
    connection, the engineer saves SAID, and the session ends. Its report."""
    node = shutil.which("node")
    assert node
    report = tmp / "report.json"
    env = {"PATH": os.environ["PATH"], "LOOM_API_KEY": token}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ["--plugin", "claude-code", "--server", url, "--org", org, "--namespace", home]
    args += ["--scenario", "labels", "--report", str(report), "--toolset", TOOLSET]
    args += ["--readns", read, "--readkey", READ_KEY, "--said", SAID]
    args += ["--end", "prompt_input_exit"]
    done = subprocess.run(
        [node, str(DRIVER), *args], env=env, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-4000:]
    out: dict[str, Any] = json.loads(report.read_text())
    return out


def _searched(s: Session, namespaces: list[str], nonce: str) -> dict[str, Any]:
    """The reply to the session's search of `namespaces`, sent again until it holds `nonce`
    or a minute passes: the last reply, which the caller judges."""
    deadline = time.monotonic() + 60.0
    while True:
        reply = s.search_reply(namespaces)
        if nonce in json.dumps(reply) or time.monotonic() >= deadline:
            return reply
        time.sleep(0.5)


def _stored_note(ch_client: Any, note: dict[str, Any]) -> list[tuple[Any, ...]]:
    """The live rows of the block of the sent note `note`, once one landed: (namespace,
    input_namespaces, derived_from_run)."""

    def stored() -> list[tuple[Any, ...]]:
        rows = ch_client.query(
            "SELECT namespace, input_namespaces, derived_from_run FROM loom.working_memory FINAL"
            " WHERE org = {org:String} AND agent = {agent:String} AND block_key = {key:String}"
            " AND tombstoned_at IS NULL",
            parameters={"org": note["org"], "agent": note["agent"], "key": note["block_key"]},
        ).result_rows
        return [tuple(r) for r in rows]

    rows: list[tuple[Any, ...]] = wait_until(stored, description="the stored note")
    return rows


# The plugin's hooks declare no session protection: the case needs a deployment without the
# mirror latch, and runs before any mirror is made (`_session_protection`).
@pytest.mark.undeclared
def test_a_coding_agent_session_reads_and_writes_within_the_engineers_own_grants(
    control_plane_url: str,
    reach: Reach,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    tmp_path: Path,
) -> None:
    url, r = control_plane_url, reach
    if not shutil.which("node") or not shutil.which("git"):
        pytest.skip("the plugin session needs node and git on PATH")
    health = httpx.get(f"{url}/v1/health", timeout=30.0, trust_env=False).json()
    if health.get("storage_authority") == "postgres":
        pytest.skip("the stored note is read from ClickHouse")
    # A: the namespace the teammate reads too; R: one only the engineer reads; K: granted to
    # the engineer and not named by the token.
    r_ns, a_ns = r.listed
    k_ns, unknown = r.unlisted, f"nowhere-{uuid.uuid4().hex[:8]}"
    person = mint_test_token(
        org=r.org, namespaces=[a_ns, r_ns], subject=r.person, is_service_account=False
    )
    teammate = mint_test_token(
        org=r.org,
        namespaces=[a_ns],
        roles=["viewer"],
        subject=r.teammate,
        is_service_account=False,
        ttl_seconds=1800,
    )
    nonces = {ns: uuid.uuid4().hex[:10] for ns in (a_ns, r_ns)}
    for ns, nonce in nonces.items():
        seeded = {"org": r.org, "namespace": ns, "agent": "seed", "memory_key": f"list-{nonce}"}
        _ok(url, person, "memory.set", {**seeded, "value": f"release checklist {nonce}"})
    seed = {"org": r.org, "namespace": r_ns, "agent": "seed", "memory_key": READ_KEY}
    _ok(url, person, "memory.set", {**seed, "value": "The release train leaves on Thursdays."})

    with httpx.Client(base_url=url, timeout=60) as c:
        # Step 1: the engineer's own agent token, made as `loom token create --personal`
        # asks for it, is of kind `personal_agent`, and its write follows the person rules.
        token = agent_token(c, r, mint_test_token)
        claims = pyjwt.decode(token, options={"verify_signature": False})
        assert claims["ck"] == "personal_agent", claims
        s = Session(c, token, "claude-code")
        wrote = {"org": r.org, "namespace": a_ns, "agent": "claude-code", "memory_key": "hello"}
        assert s.hook("memory.set", {**wrote, "value": "first note"}).status_code == 200

        def writer() -> tuple[str, str] | None:
            rows = ch_client.query(
                "SELECT args['writer_rule'], args['writer_kind'] FROM loom.agent_events"
                " WHERE org = {org:String} AND subject = {sub:String}"
                " AND operation = 'memory.set' AND success",
                parameters={"org": r.org, "sub": claims["sub"]},
            ).result_rows
            return (str(rows[0][0]), str(rows[0][1])) if rows else None

        noted = wait_until(writer, max_wait=30.0, description="the write's ledger row")
        assert noted == ("person", "personal_agent")

        # Step 2: the listing holds each tool once.
        hello = {"protocolVersion": "2025-11-25", "capabilities": {}}
        s.rpc("initialize", {**hello, "clientInfo": {"name": "claude-code", "version": "1"}})
        names = [t["name"] for t in s.rpc("tools/list", {})["result"]["tools"]]
        assert len(names) == len(set(names)), names
        assert names.count("loom_search") == names.count("loom_op") == 1, names

        # Step 3: a search of A, R, K and a name nobody registered answers from the listed
        # namespace it names first, counts two unread, and names neither K nor the unknown
        # name, with A first and with R first. The memory search reads the names in the
        # request's order, and a close match in the first ends it before the second.
        for first, second in ((a_ns, r_ns), (r_ns, a_ns)):
            reply = _searched(s, [first, second, k_ns, unknown], nonces[first])
            text = json.dumps(reply)
            assert reply["result"].get("isError") is not True, reply
            assert nonces[first] in text, text
            answer = reply["result"]["structuredContent"]
            assert answer["namespaces_unread_count"] == 2, answer
            assert k_ns not in text and unknown not in text

        # Step 4: the joined repository is read; the restricted one the token does not name
        # answers as a name nobody registered, byte for byte once the name is put in place.
        def status(namespace: str) -> httpx.Response:
            return s.hook("code.index_status", {"org": r.org, "namespace": namespace})

        joined = status(r.joined)
        if joined.status_code == 412:
            pytest.skip("code plane disabled on this server (LOOM_CODE_INTEL_ENABLED=false)")
        assert joined.status_code == 200, joined.text[:400]
        restricted, missing = status(r.restricted), status(unknown)
        assert restricted.status_code == missing.status_code != 200, missing.text[:400]
        assert restricted.text.replace(r.restricted, unknown) == missing.text

    # Step 5: the plugin's session: the note written after reading R is stored labelled
    # with R, served to the engineer and withheld from the teammate; the saved rule
    # declares nothing and the teammate reads it.
    session = _session(url, r.org, token, a_ns, r_ns, tmp_path)
    assert session["read"]["found"] is True, session["read"]
    run = session["helper"]["X-Loom-Run-Id"]
    notes = [n for n in session["notes"] if n["path"] == "/v1/working_memory.set"]
    assert notes and all(n["status"] == 200 for n in notes), notes
    sent = [
        json.loads(q["body"]) for q in session["requests"] if q["path"] == "/v1/working_memory.set"
    ]
    assert all(body["derived_from_run"] == run for body in sent), sent
    note = sent[-1]
    # The stored label names R with its incarnation; the write's answer names R alone.
    assert _stored_note(ch_client, note) == [(shadow_of(a_ns), [f"{r_ns}#0"], run)]
    block = {k: note[k] for k in ("org", "namespace", "agent", "block_key")}
    assert _ok(url, token, "working_memory.get", block)["found"] is True
    assert _ok(url, teammate, "working_memory.get", block)["found"] is False
    [save] = [
        q
        for q in session["requests"]
        if q["path"] == "/v1/memory.set"
        and any(t.startswith("save:") for t in json.loads(q["body"]).get("tags", []))
    ]
    assert save["status"] == 200, save.get("answer")
    rule = json.loads(save["body"])
    assert rule["value"] == SAID and not {"derived_from_run", "derived_from", "labels"} & set(rule)
    keyed = {k: rule[k] for k in ("org", "namespace", "agent", "memory_key")}
    got = _ok(url, teammate, "memory.get", keyed)
    assert (got["found"], got["value"]) == (True, SAID), got

    # Step 6: the session's search and write rows name the plugin's agent and the listing,
    # and its read receipts name no namespace outside A, R and the repository it read.
    called = {"search.query", "memory.set", "working_memory.set"}

    def ledger() -> list[tuple[str, str, str]]:
        rows = ch_client.query(
            "SELECT operation, agent, args['toolset'] FROM loom.agent_events"
            " WHERE org = {org:String} AND subject = {sub:String}"
            " AND operation IN {ops:Array(String)}",
            parameters={"org": r.org, "sub": claims["sub"], "ops": sorted(called)},
        ).result_rows
        out = [(str(op), str(agent), str(listing)) for op, agent, listing in rows]
        return out if called <= {row[0] for row in out} else []

    rows = wait_until(ledger, max_wait=30.0, description="the session's ledger rows")
    assert {(agent, listing) for _, agent, listing in rows} == {("claude-code", TOOLSET)}, rows
    auditor = mint_test_token(
        org=r.org, namespaces=["*"], roles=["org_admin"], subject=f"auditor-{uuid.uuid4().hex[:6]}"
    )

    def read_namespaces() -> set[str] | None:
        out = _ok(url, auditor, "audit.reads", {"org": r.org, "limit": 500})
        mine = {
            target_of(row["namespace"]) for row in out["rows"] if row["token_id"] == claims["jti"]
        }
        return mine if r_ns in mine else None

    seen = wait_until(read_namespaces, max_wait=60.0, description="the session's read receipts")
    assert seen is not None and seen <= {a_ns, r_ns, r.joined}, seen
    # Outcome: the session read only within the engineer's grants narrowed to A and R, and
    # code by the join rule, with no registration, second entry or consent step.
