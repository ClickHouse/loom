"""Source worker setup answers only a collection administrator, for an account link or
the approved profiles a collection member, or for a worker source a collection writer,
and refuses with a status that says nothing about the collection's approvals, accounts
or sources.

A writer is refused the administrator operations and a viewer the source operations by
the role gate, and a token bounded below the namespace every operation by the read-scope
gate. A service token is not a personal protected sign-in, and the caller check runs
before the deployment's provision is consulted, so it gets `denied` whether or not the
server has a worker routes file, never `unavailable`, a profile, a generation, a
connection, a preview or a source. Needs a server that enforces auth; skips otherwise.

The `loom knowledge source worker-*` commands, run as subprocesses, are answered when a
person reads their output at a terminal and refused when it is piped, and a piped
`ingest-transcript` is refused with nothing stored. Those cases also need mirrored
sources on, and the preview and registration the bundled worker fixture
(`LOOM_TEST_SOURCE_WORKER_HARNESS` names its `harness.json`); each skips otherwise.
"""

from __future__ import annotations

import json
import os
import pty
import subprocess
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.unit.cli_declaration_cases import HINT

_SOURCE = {
    "name": "handbook",
    "worker_id": str(uuid.uuid4()),
    "profile_digest": "a" * 64,
    "connection_id": str(uuid.uuid4()),
    "mode": "live",
    "selection": [{"type": "resource", "id": "doc:one"}],
}
_BODIES = {
    "knowledge.source.worker_accounts": {},
    "knowledge.source.worker_profiles": {},
    "knowledge.source.worker_approve": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "modes": ["live"],
        "expected_generation": "0",
    },
    "knowledge.source.worker_disconnect": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
    },
    "knowledge.source.worker_enroll": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "connection_id": str(uuid.uuid4()),
        "connection_generation": "1",
    },
    "knowledge.source.worker_preview": _SOURCE,
    "knowledge.source.worker_register": {**_SOURCE, "fingerprint": "a" * 64, "evidence": "x"},
}
_ADMIN_OPS = ["knowledge.source.worker_approve", "knowledge.source.worker_profiles"]
_SOURCE_OPS = ["knowledge.source.worker_preview", "knowledge.source.worker_register"]
# Whatever a refused answer carries, none of these.
_ANSWER_FIELDS = (
    "profiles",
    "approval_generation",
    "connection_id",
    "connection_generation",
    "fingerprint",
    "evidence",
    "source_id",
    "name",
)


def _call(base: str, token: str, op: str, org: str, namespace: str) -> httpx.Response:
    body = {"org": org, "namespace": namespace, **_BODIES[op]}
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


@pytest.fixture
def scope(control_plane_url: str) -> tuple[str, str]:
    if (
        httpx.post(f"{control_plane_url}/v1/insights.catalog", json={}, timeout=30).status_code
        != 401
    ):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    return unique_org("worker-setup"), f"docs-{uuid.uuid4().hex[:8]}"


@pytest.mark.parametrize("op", _ADMIN_OPS)
def test_a_writer_is_refused_by_the_role_gate(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    assert _call(control_plane_url, token, op, org, namespace).status_code == 403


@pytest.mark.parametrize("op", sorted(_BODIES))
def test_an_administrator_without_a_protected_session_learns_nothing(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not any(body.get(field) for field in _ANSWER_FIELDS), body


@pytest.mark.parametrize("op", _SOURCE_OPS)
def test_a_viewer_is_refused_a_worker_source_by_the_role_gate(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    assert _call(control_plane_url, token, op, org, namespace).status_code == 403


@pytest.mark.parametrize("op", _SOURCE_OPS)
def test_a_writer_without_a_protected_session_registers_nothing(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not any(body.get(field) for field in _ANSWER_FIELDS), body
    listed = httpx.post(
        f"{control_plane_url}/v1/knowledge.source.list",
        json={"org": org, "namespace": namespace},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["sources"] == [], listed.text


def test_a_viewer_without_a_protected_session_sees_no_profile_or_account(
    control_plane_url: str, mint_test_token, scope: tuple[str, str]
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    r = _call(control_plane_url, token, "knowledge.source.worker_accounts", org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not body.get("profiles") and not body.get("next_page"), body


def test_a_viewer_without_a_protected_session_links_no_account(
    control_plane_url: str, mint_test_token, scope: tuple[str, str]
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    r = _call(control_plane_url, token, "knowledge.source.worker_enroll", org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not body.get("connection_id") and not body.get("connection_generation"), body


@pytest.mark.parametrize("op", sorted(_BODIES))
@pytest.mark.parametrize("scope_claim", [{"read_user_id": "u1"}, {"read_scope": "own_user"}])
def test_a_token_bounded_below_the_namespace_is_refused(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str, scope_claim
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"], **scope_claim)
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 403, r.text


# ---- the `loom` commands, run as a person would and as a pipeline would --------------
# A server that enforces auth and has mirrored sources on answers worker setup only to a
# call that declares session protection. The commands run as subprocesses: standard
# output on a pseudo-terminal is a person reading it, a pipe is anything else.

# What decides a declaration besides the output: the test sets none of them.
_DECIDING = ("LOOM_SESSION_PROTECTION", "LOOM_CLIENT_ID", "LOOM_API_KEY", "LOOM_API_KEY_FILE")
_DECLARED = {"X-Loom-Session-Protection": "v1"}
_HARNESS = "LOOM_TEST_SOURCE_WORKER_HARNESS"


def _drain(fd: int, into: list[bytes]) -> None:
    """Everything written to the terminal `fd` leads, until its last writer closes it."""
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError:  # Linux answers EIO once the other end is closed
            return
        if not chunk:
            return
        into.append(chunk)


def _loom(argv: list[str], home: Path, *, terminal: bool) -> tuple[int, str, str]:
    """Run `loom <argv>` with an empty home: (exit code, standard output, standard
    error). With `terminal`, standard output is a pseudo-terminal; standard error is a
    pipe either way."""
    env = {name: value for name, value in os.environ.items() if name not in _DECIDING}
    env["HOME"] = str(home)
    command = [sys.executable, "-m", "server.cli", *argv]
    if not terminal:
        done = subprocess.run(
            command,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=180,
            check=False,
        )
        return done.returncode, done.stdout.decode(), done.stderr.decode()
    lead, follow = pty.openpty()
    try:
        process = subprocess.Popen(
            command, stdout=follow, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env
        )
    finally:
        os.close(follow)
    written: list[bytes] = []
    reader = threading.Thread(target=_drain, args=(lead, written))
    reader.start()
    try:
        _, err = process.communicate(timeout=180)
    finally:
        process.kill()
        reader.join()
        os.close(lead)
    return process.returncode, b"".join(written).decode().replace("\r\n", "\n"), err.decode()


def _identity(ch_client: Any, org: str, subject: str) -> None:
    """The directory contact a personal sign-in resolves through, as a trusted input."""
    ch_client.insert(
        "loom.namespaces",
        [[org, f"identity-{subject}", subject, f"{subject}@example.test", "", True]],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "contact_email",
            "password_hash",
            "active",
        ],
    )


def _person(mint_test_token: Any, org: str, namespaces: list[str], role: str, subject: str) -> str:
    """A person's own sign-in with a session id, which worker setup requires."""
    return str(
        mint_test_token(
            org=org,
            namespaces=namespaces,
            roles=[role],
            subject=subject,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
        )
    )


@pytest.fixture
def mirrored(control_plane_url: str, mint_test_token: Any, scope: tuple[str, str]) -> None:
    """Skip unless the server has mirrored sources on: it then refuses an undeclared
    session-content call before reading its body."""
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    refused = httpx.post(
        f"{control_plane_url}/v1/conversation.append",
        json={},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    detail = refused.json().get("detail")
    code = detail.get("code") if isinstance(detail, dict) else ""
    if (refused.status_code, code) != (409, "SESSION_PROTECTION_REQUIRED"):
        pytest.skip("needs a server with LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED=true")


def _accounts(base: str, token: str, namespace: str) -> list[str]:
    command = ["knowledge", "source", "worker-accounts", "--namespace", namespace]
    return [*command, "--server-url", base, "--token", token]


@pytest.mark.usefixtures("mirrored")
def test_the_cli_lists_worker_accounts_for_a_person(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    scope: tuple[str, str],
    tmp_path: Path,
) -> None:
    """Fails when a person's `worker-accounts` at a terminal is answered `denied` (the
    command sent no declaration), when the same command with its output piped is
    answered anything else (a pipe declared), or when the piped refusal does not say why.
    A terminal on standard error alone must not declare, so it is a pipe here."""
    org, namespace = scope
    _identity(ch_client, org, "erin")
    token = _person(mint_test_token, org, [namespace], "admin", "erin")
    argv = _accounts(control_plane_url, token, namespace)

    code, out, err = _loom(argv, tmp_path, terminal=True)
    answer = json.loads(out)
    # `ok` where a worker is provisioned, `unavailable` where none is.
    assert answer["status"] in ("ok", "unavailable"), (answer, err)
    assert code == (0 if answer["status"] == "ok" else 1)
    assert HINT not in err

    code, out, err = _loom(argv, tmp_path, terminal=False)
    assert code == 1 and json.loads(out)["status"] == "denied", (out, err)
    assert err.splitlines() == ["knowledge.source.worker_accounts → denied", HINT]


def _messages(ch_client: Any, org: str, namespace: str, threads: list[str]) -> dict[str, int]:
    """The stored messages of each of `threads`, by thread."""
    rows = ch_client.query(
        "SELECT thread_id, count() FROM loom.conversations WHERE org = {org:String} "
        "AND namespace = {ns:String} AND thread_id IN {threads:Array(String)} GROUP BY thread_id",
        parameters={"org": org, "ns": namespace, "threads": threads},
    ).result_rows
    return {str(thread): int(n) for thread, n in rows}


@pytest.mark.usefixtures("mirrored")
def test_piped_calls_are_all_refused_once_the_deployment_latch_is_on(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    scope: tuple[str, str],
    tmp_path: Path,
) -> None:
    """Twenty `ingest-transcript` runs at once, output piped, beside `worker-accounts`
    runs at a terminal. Fails when one transcript run is admitted or stores a message
    (the command declared, or the gate let an undeclared call through under load), or
    when a terminal run among them is refused. A declared write to a thread of its own
    lands first, so the empty threads are read from a table that shows a stored one."""
    org, namespace = scope
    _identity(ch_client, org, "erin")
    person = _person(mint_test_token, org, [namespace], "admin", "erin")
    writer = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    transcript = tmp_path / "chat.json"
    transcript.write_text(json.dumps([{"role": "user", "content": "hello"}]), encoding="utf-8")
    threads = [f"piped-{i}-{uuid.uuid4().hex[:8]}" for i in range(20)]
    sentinel = f"declared-{uuid.uuid4().hex[:8]}"

    def declared(token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        answer = httpx.post(
            f"{control_plane_url}/v1/{op}",
            json={"org": org, "namespace": namespace, **body},
            headers={"Authorization": f"Bearer {token}", **_DECLARED},
            timeout=30,
        )
        assert answer.status_code == 200, answer.text
        return dict(answer.json())

    # The namespace records conversations, so only the gate keeps a transcript out.
    admin = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    declared(admin, "conversation.set_logging", {"enabled": True})
    turn = {"agent": "cli", "thread_id": sentinel, "msg_id": "m1", "role": "user"}
    landed = declared(writer, "conversation.append", {**turn, "content": "hello"})
    assert landed["stored"] is True, landed

    def ingest(thread: str) -> tuple[int, str, str]:
        argv = ["ingest-transcript", "--file", str(transcript), "--namespace", namespace]
        argv += ["--org", org, "--thread-id", thread]
        return _loom(
            [*argv, "--server-url", control_plane_url, "--token", writer], tmp_path, terminal=False
        )

    def accounts(_: int) -> tuple[int, str, str]:
        return _loom(_accounts(control_plane_url, person, namespace), tmp_path, terminal=True)

    with ThreadPoolExecutor(max_workers=24) as pool:
        ingests = [pool.submit(ingest, thread) for thread in threads[:10]]
        listed = [pool.submit(accounts, i) for i in range(4)]
        ingests += [pool.submit(ingest, thread) for thread in threads[10:]]
        refused = [run.result() for run in ingests]
        answered = [run.result() for run in listed]

    for code, out, err in refused:
        assert code == 6 and out == "", (code, out, err)
        assert "HTTP 409 SESSION_PROTECTION_REQUIRED" in err, err
    for _, out, err in answered:
        assert json.loads(out)["status"] in ("ok", "unavailable"), (out, err)
    assert _messages(ch_client, org, namespace, [sentinel, *threads]) == {sentinel: 1}


@pytest.mark.usefixtures("mirrored")
def test_the_cli_previews_with_save_and_registers_at_a_terminal(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, tmp_path: Path
) -> None:
    """With the bundled worker fixture serving one of its orgs: a person previews a
    selection with `--resource` and `--save`, then registers it from the saved file,
    both at a terminal and with no redirect between them. Fails when either command is
    refused there, when the saved file is not the one the registration accepts, or when
    the summary prints the preview's fingerprint or evidence. Skips where the server
    has no worker profile provisioned for the fixture."""
    from bench.source_worker_copies import admin_name, collection_name, resource_id

    path = os.environ.get(_HARNESS) or pytest.skip(f"needs {_HARNESS} (the worker fixture's file)")
    harness = json.loads(Path(path).read_text(encoding="utf-8"))
    org, worker_id = harness["orgs"][0], harness["worker_id"]
    account = next(a for a in harness["accounts"] if a["org"] == org and a["kind"] == "resource")
    namespace, owner = collection_name(account["collection"]), account["owner"]
    digest = harness["profiles"]["resource"]
    for subject in (admin_name(0), owner):
        _identity(ch_client, org, subject)
    admin = _person(mint_test_token, org, ["*"], "org_admin", admin_name(0))
    member = _person(mint_test_token, org, [namespace], "writer", owner)

    def call(token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        return httpx.post(
            f"{control_plane_url}/v1/{op}",
            json={"org": org, "namespace": namespace, **body},
            headers={"Authorization": f"Bearer {token}", **_DECLARED},
            timeout=60,
        )

    # A collection an earlier run of the same fixture made is kept; the grant repeats.
    call(admin, "collection.create", {})
    granted = call(admin, "grants.create", {"subject": owner, "role": "writer"})
    assert granted.status_code == 200, granted.text
    listed = call(admin, "knowledge.source.worker_profiles", {}).json()
    assert listed["status"] in ("ok", "unavailable"), listed
    offered = {(p["worker_id"], p["profile_digest"]): p for p in listed.get("profiles") or []}
    profile = offered.get((worker_id, digest))
    if profile is None:
        pytest.skip("the server has no worker profile provisioned for the fixture")
    setup = {"worker_id": worker_id, "profile_digest": digest}
    # An approval replaces the stored one, so it keeps what the collection approves.
    approval = {
        "modes": sorted({*profile["approved_modes"], "live"}),
        "team_access": profile["approved_team_access"],
        "expected_generation": profile["approval_generation"],
    }
    approved = call(admin, "knowledge.source.worker_approve", {**setup, **approval}).json()
    assert approved["status"] == "ok", approved
    link = {"connection_id": account["connection_id"], "connection_generation": "1"}
    enrolled = call(member, "knowledge.source.worker_enroll", {**setup, **link}).json()
    assert enrolled["status"] == "ok", enrolled

    name = f"cli{uuid.uuid4().hex[:8]}"
    source = ["--namespace", namespace, "--name", name, "--worker-id", worker_id]
    source += ["--profile-digest", digest, "--connection-id", account["connection_id"]]
    source += ["--mode", "live", "--resource", resource_id("resource", 0, 0)]
    source += ["--server-url", control_plane_url, "--token", member]
    saved = tmp_path / "preview.json"

    preview = ["knowledge", "source", "worker-preview", *source, "--save", str(saved)]
    code, out, err = _loom(preview, tmp_path, terminal=True)
    assert code == 0, (out, err)
    assert out.splitlines()[0] == "status: ok" and out.splitlines()[-1] == f"saved: {saved}"
    answer = json.loads(saved.read_text(encoding="utf-8"))
    assert answer["status"] == "ok" and answer["selected"] == 1
    assert answer["fingerprint"] not in out and answer["evidence"] not in out
    assert saved.stat().st_mode & 0o777 == 0o600

    register = ["knowledge", "source", "worker-register", *source, "--preview-file", str(saved)]
    code, out, err = _loom(register, tmp_path, terminal=True)
    assert code == 0, (out, err)
    registered = json.loads(out)
    assert registered["status"] == "ok" and registered["source_id"], registered
    sources = httpx.post(
        f"{control_plane_url}/v1/knowledge.source.list",
        json={"org": org, "namespace": namespace},
        headers={"Authorization": f"Bearer {member}", **_DECLARED},
        timeout=30,
    ).json()["sources"]
    assert name in [s["name"] for s in sources], sources
