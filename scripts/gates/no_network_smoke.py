"""A server under the settings of docs/operations/run-with-no-network.md, started here
and asked with no token over loopback: memories and documents are written and found by
questions that share no content word with them, a checkout added by its path is indexed
and answers a search, a definition and its callers, the server says its outbound host
check is enforced, and a webhook to a hosted provider's default host is refused. Health
counts no unlisted host before that call and one after it, and the ledger of a server
from source holds no row before it and one row after it.

    python scripts/gates/no_network_smoke.py --server source --work <new dir> --models <dir>

`--server source` starts this checkout's server on the ClickHouse the caller's
`LOOM_CH_*` variables name, an empty one: the server applies the migrations as it
starts, so the tables get the local model's width. It needs `LOOM_CH_HOST` and
`LOOM_CH_PORT`: the script reads that ClickHouse too, in the database `loom` over http,
so it refuses `LOOM_CH_DATABASE` and `LOOM_CH_SECURE` and tells the server http whatever
the port. `--server lite` starts `clickhouse-loom-lite --ephemeral` from PATH. Neither
gets another `LOOM_*` variable of the caller's. `--work` is a directory this run makes;
`--models` holds the local embedding model's files, which neither start fetches.
`--fence-gid` is the group scripts/gates/no_network_fence.sh fences: this process and
the server must run as that script's `run` starts a command, as a user that is not
root, in that group and no other, with no capability and with `no_new_privs` set.

The script changes no firewall rule and runs no sudo. A run outside the fence leaves
`--fence-gid` out: it shows what the settings refuse, not that nothing else was tried.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

ROOT = Path(__file__).resolve().parents[2]
# The org of a single-user server's one user (`self_signup_org`), and this run's namespace.
ORG = "dev"
NAMESPACE = "no-network"
# The four lines of docs/operations/run-with-no-network.md, and a short pass interval
# for the worker that indexes the checkout; `environment` adds the two directories.
SETTINGS = {
    "LOOM_OUTBOUND_HOSTS_MODE": "enforce",
    "LOOM_OUTBOUND_HOSTS_IMPLICIT": "false",
    "LOOM_ADOPTION_TELEMETRY_ENABLED": "false",
    "LOOM_LLM_PROVIDER": "fake",
    "LOOM_CODE_INGEST_INTERVAL_SECONDS": "10",
}
# What Loom Lite's defaults give its server (`LITE_DEFAULTS`, server/settings/__init__.py)
# and a server from source is told: no sign-in, so the caller with no token is the one
# user; the local embedder; the workers in this process; a stop that waits for no load
# balancer; no compiler tier. A process outside a deployment also names itself.
SOURCE_SETTINGS = {
    "LOOM_AUTH_REQUIRED": "false",
    "LOOM_EMBEDDING_MODEL": "local",
    "LOOM_BACKGROUND_WORKERS": "on",
    "LOOM_SHUTDOWN_READY_DELAY_S": "0",
    "LOOM_INSTANCE_LABEL": "ci:no-network",
    **{
        f"LOOM_CODE_SCIP_{tier}_ENABLED": "false"
        for tier in ("DELTA", "FULL", "TS_DELTA", "PY_DELTA", "GO_DELTA", "JVM_DELTA")
    },
}
# Each question shares no content word with the text it must find first, so the local
# model's vectors find it, not the words.
MEMORIES = {
    "deploys": "Deploys run on Tuesday and Thursday only.",
    "harbour": "Boats leave the harbour before the tide turns.",
    "orchard": "Apples in the orchard are picked in October.",
}
MEMORY_QUESTION = "which days of the week do releases go out"
DOCUMENTS = {
    "handbook/expenses.md": "Travel costs are paid back within thirty days of a trip.",
    "handbook/laptops.md": "A broken laptop is swapped at the front desk.",
    "handbook/parking.md": "Visitors leave their cars behind the east gate.",
}
DOCUMENT_QUESTION = "how soon is money spent on a business journey reimbursed"
# What a document's write says embedded it: the local model, at its width.
EMBEDDER = {"embedding_model": "local", "embedding_dim": 384}
# The fixture repository. `welcome` calls `greet` in the file that defines it: a first
# index resolves a file's calls against the names indexed before its round, so a call
# into another file of the same round can stay unbound.
FIXTURE = {
    "greeting.py": (
        'def greet(name: str) -> str:\n    return "Hello " + name\n\n\n'
        'def welcome() -> str:\n    return greet("Loom")\n'
    ),
    "farewell.py": 'def farewell(name: str) -> str:\n    return "Goodbye " + name\n',
}
# The default host of an endpoint setting (`openai_base_url`): listed while the implicit
# listing is on, so its refusal shows the listing is off. The secret is never read: the
# check comes first.
UNLISTED = "api.openai.com"
SECRET_REF = "LOOM_WEBHOOK_SECRET_DEV__HOOK"
# The variables that would send a server from source's rows where `ledger` does not read
# them: it reads the database `loom` over http.
UNREAD = ("LOOM_CH_DATABASE", "LOOM_CH_SECURE")
# What Health says, to a caller with no token, of the hour's calls to unlisted hosts.
ONE_HOST = "Calls to 1 unlisted host in the last hour; some were refused."
START_WAIT_S = 600  # a server from source applies every migration to an empty database
INDEX_WAIT_S = 600
# A server process reads the hour's refusal rows for Health at most once a minute, so an
# answer given later than this after a send comes from a read made after it.
HEALTH_READ_S = 65
# How long Health is asked again while it does not answer and, after the refused call,
# while it counts none: a read of the rows made before that call's row landed is kept a
# minute.
HEALTH_WAIT_S = 130
# How long a stop waits for the server to end, asked and then killed.
STOP_WAIT_S = 60
POLL_S = 2
# The most sends of one call while the server answers 5xx and calls it retryable.
SENDS = 5

# The smoke's own calls go to loopback, never through a proxy the environment names.
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def answer(url: str, body: dict[str, Any] | None = None) -> tuple[int, str]:
    """The status and the text `url` answers a POST of `body` with, or a GET without
    one; a refusal's too."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with DIRECT.open(request, timeout=120) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode()


def call(url: str, name: str, /, **body: Any) -> tuple[int, str, int]:
    """The status and the text the op `name` answers the one user, and the number of
    sends that took: a call with no token, in this run's org. A 5xx the server calls
    retryable is sent again after the wait it names: a server that is starting can be
    too busy for one statement of its store. A second send of a write changes no answer
    the check reads but the path add's, which `added_by_path` reads: a memory and a
    document are written by a key, and a webhook the outbound host check refuses is
    answered 422 at once, so a send answered 5xx was not refused and wrote no row."""
    for left in reversed(range(SENDS)):
        status, said = answer(f"{url}/v1/{name}", {"org": ORG, **body})
        detail = None
        with contextlib.suppress(ValueError, AttributeError):
            detail = json.loads(said).get("detail") if status >= 500 else None
        if not left or not isinstance(detail, dict) or detail.get("retryable") is not True:
            break
        print(f"{name} answered {status} {detail.get('code')}, retryable: sent again", flush=True)
        time.sleep(float(detail.get("retry_after_s") or POLL_S))
    return status, said, SENDS - left


def op(url: str, name: str, /, **body: Any) -> dict[str, Any]:
    """What the op `name` answers `call` with a 200."""
    status, said, _ = call(url, name, **body)
    assert status == 200, f"{name} answered {status}: {said}"
    return dict(json.loads(said))


class Launch(NamedTuple):
    """How one kind of server starts: its command, the settings it adds, what says it
    serves, which answers its address and its process id once it does, and the log its
    server writes where that is not the command's output."""

    command: list[str]
    settings: dict[str, str]
    serving: Callable[[subprocess.Popen[bytes]], tuple[str, int] | None]
    log: Callable[[], Path] | None = None


def source() -> Launch:
    """This checkout's server on a free loopback port, on the caller's ClickHouse. It
    serves once Health answers from the started process."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    url = f"http://127.0.0.1:{port}"

    def serving(server: subprocess.Popen[bytes]) -> tuple[str, int] | None:
        # The port was free when it was picked, and the server binds it only when its
        # start has ended: another server can take it in between. Health names its
        # process (`instance` is hostname:pid), so an answer from another one is not
        # this server's, whose start then fails on the port.
        with contextlib.suppress(OSError, ValueError, AttributeError):
            status, said = answer(f"{url}/v1/health")
            process = str(json.loads(said).get("instance", "")).rpartition(":")[2]
            if status == 200 and process == str(server.pid):
                return url, server.pid
        return None

    uvicorn = [sys.executable, "-m", "uvicorn", "server.main:app", "--app-dir", str(ROOT)]
    clickhouse = {k: v for k, v in os.environ.items() if k.startswith("LOOM_CH_")}
    # Left unset, the scheme follows the port, TLS on 8443, and `ledger` reads over http.
    settings = {**SOURCE_SETTINGS, **clickhouse, "LOOM_CH_SECURE": "false"}
    return Launch([*uvicorn, "--host", "127.0.0.1", "--port", str(port)], settings, serving)


def lite(ready: Path) -> Launch:
    """Loom Lite on a directory and a port of its own, which the file `ready` names; its
    server writes its log in that directory."""

    def serving(_: subprocess.Popen[bytes]) -> tuple[str, int] | None:
        with contextlib.suppress(OSError, ValueError):
            named = json.loads(ready.read_text())
            return str(named["url"]), int(named["server_pid"])
        return None

    def log() -> Path:
        return Path(json.loads(ready.read_text())["path"], "lite.log")

    command = ["clickhouse-loom-lite", "--ephemeral", "--ready-file", str(ready)]
    return Launch(command, {}, serving, log)


def environment(launch: Launch, work: Path, models: Path) -> dict[str, str]:
    """The caller's environment without its `LOOM_*` variables, then the settings."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    return {
        **env,
        **SETTINGS,
        "LOOM_LOCAL_EMBEDDING_MODEL_DIR": str(models),
        "LOOM_CODE_LOCAL_ROOTS": str(work / "src"),
        **launch.settings,
    }


def tail(log: Path) -> None:
    """The last lines of `log`, on stderr."""
    print("\n".join(log.read_text(errors="replace").splitlines()[-200:]), file=sys.stderr)


@contextlib.contextmanager
def served(launch: Launch, work: Path, models: Path) -> Iterator[tuple[str, int]]:
    """The address and the process id of the server `launch` starts in `work`, once it
    serves. It is stopped on the way out, and a failure prints the end of its logs."""
    log = work / "server.log"
    found: tuple[str, int] | None = None
    with log.open("wb") as out:
        server = subprocess.Popen(
            launch.command,
            cwd=work,
            env=environment(launch, work, models),
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # the leader of a group, which the stop kills
        )
    try:
        deadline = time.monotonic() + START_WAIT_S
        while (found := launch.serving(server)) is None:
            assert server.poll() is None, f"the server exited with {server.returncode}"
            assert time.monotonic() < deadline, f"no server after {START_WAIT_S} s"
            time.sleep(POLL_S)
        yield found
    except BaseException:
        tail(log)
        # A Loom Lite that did not get to serve names no directory.
        with contextlib.suppress(OSError, ValueError):
            if launch.log is not None:
                tail(launch.log())
        raise
    finally:
        # A server from source and what it started are one group. Loom Lite's supervisor
        # stops its own children, each the leader of a session: asked to stop, it asks
        # them, and kills them 30 s later. The kill follows every stop, whether or not
        # the wait ended: a process that ended can leave a child in its group, a
        # supervisor may not have ended, and a group that is gone is no error. Loom
        # Lite's server is killed by the process id the ready file gave; nothing names
        # its extractor to this script.
        server.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            server.wait(STOP_WAIT_S)
        for leader in {server.pid, found[1] if found else server.pid}:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(leader, signal.SIGKILL)
        # A killed process ends at once. One that does not is named and left to the
        # runner: the check's outcome stays its own.
        try:
            server.wait(STOP_WAIT_S)
        except subprocess.TimeoutExpired:
            left = f"process {server.pid} had not ended {STOP_WAIT_S} s after it was killed"
            print(left, file=sys.stderr)


def fixture(src: Path) -> Path:
    """A repository at `src`/fixture: the two files in one commit on branch `main`."""
    repo = src / "fixture"
    repo.mkdir(parents=True)
    for name, text in FIXTURE.items():
        (repo / name).write_text(text)
    author = ["-c", "user.name=smoke", "-c", "user.email=smoke@example.com"]
    for command in (
        ["init", "-q", "-b", "main"],
        ["add", "--", *FIXTURE],
        [*author, "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"],
    ):
        subprocess.run(["git", "-C", str(repo), *command], check=True)
    return repo


def in_group(gid: int, pid: int) -> None:
    """The process `pid` runs as the fence starts a command: as one user that is not
    root and in the group `gid`, each real, effective, saved and for files, in no other
    group, with no capability and with `no_new_privs` set. The fence matches a socket by
    its group: root or a process that holds a capability could change its group, one
    that kept another group could take it back or open what that group may, and one that
    may gain a privilege could leave the group through a setuid or setgid program."""
    lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    status = {name: said.split() for name, _, said in (line.partition(":") for line in lines)}
    users = set(status["Uid"])
    fenced = {
        "Uid": (len(users) == 1 and users != {"0"}, "one user four times, not 0"),
        "Gid": (set(status["Gid"]) == {str(gid)}, f"{gid} four times"),
        "Groups": (set(status["Groups"]) <= {str(gid)}, f"no group but {gid}"),
        "CapPrm": (set("".join(status["CapPrm"])) == {"0"}, "no capability"),
        "NoNewPrivs": (status["NoNewPrivs"] == ["1"], "1"),
    }
    for line, (holds, wanted) in fenced.items():
        assert holds, (
            f"process {pid} is outside the fence: the {line} line of its status holds "
            f"{status[line]}, where the fence leaves {wanted}"
        )


def memories_and_documents(url: str) -> None:
    """Each written text is the first hit of the question that shares no content word
    with it, and a document's write names the local model at its width."""
    where = {"namespace": NAMESPACE, "agent": "smoke"}
    for key, value in MEMORIES.items():
        op(url, "memory.set", **where, memory_key=key, value=value)
    hits = op(url, "memory.search", **where, query=MEMORY_QUESTION)["results"]
    assert [hit["memory_key"] for hit in hits][:1] == ["deploys"], hits
    for uri, text in DOCUMENTS.items():
        added = op(url, "knowledge.add", namespace=NAMESPACE, source_uri=uri, content=text)
        embedder = {key: added.get(key) for key in EMBEDDER}
        assert embedder == EMBEDDER, f"knowledge.add of {uri} embedded with {embedder}"
    hits = op(url, "knowledge.search", namespace=NAMESPACE, query=DOCUMENT_QUESTION)["results"]
    assert [hit["source_uri"] for hit in hits][:1] == ["handbook/expenses.md"], hits


def added_by_path(url: str, repo: Path) -> str:
    """The namespace of the checkout at `repo`, added by its path: an entry named by a
    hash of the path, on the branch the checkout is on. The registry refuses a checkout
    it holds, so that refusal of a send after the first says an earlier send's add
    landed, and the entry is the one path entry the listing holds. The same refusal of
    the first send is an entry this run did not add, and fails."""
    status, said, sends = call(url, "code.repo.add", repo=str(repo))
    refused = json.loads(said).get("detail") if status == 422 and sends > 1 else None
    if isinstance(refused, dict) and refused.get("code") == "REPO_EXISTS":
        listed = op(url, "code.repos")["repos"]
        paths = [entry for entry in listed if entry["repo"].startswith("local/")]
        assert len(paths) == 1, f"code.repo.add was refused as a second add, of {listed}"
        added = paths[0]
    else:
        assert status == 200, f"code.repo.add answered {status}: {said}"
        added = dict(json.loads(said))
    assert re.fullmatch("local/[0-9a-f]{10}/fixture", added["repo"]), added
    assert added["branch"] == "main", added
    print(f"added {added['repo']} on {added['branch']} as {added['namespace']}", flush=True)
    return str(added["namespace"])


def first_index(url: str, namespace: str) -> None:
    """Wait until the workers have cloned, indexed and embedded the entry of `namespace`."""
    deadline = time.monotonic() + INDEX_WAIT_S
    while True:
        listed: list[dict[str, Any]] = op(url, "code.repos")["repos"]
        entry = next((row for row in listed if row["namespace"] == namespace), {})
        stage = entry.get("stage", "not listed")
        if stage == "ready":
            return
        waits = stage != "error" and time.monotonic() < deadline
        assert waits, f"no first index of {namespace}: {stage} {entry.get('stage_detail', '')}"
        time.sleep(POLL_S)


def code_answers(url: str, namespace: str) -> None:
    """A search for `greet` answers it first, its definition is answered, and `welcome`
    calls it: what the parser tier gives, with no compiler tier running."""
    found = op(url, "code.search", namespace=namespace, query="greet")["results"]
    assert [unit.get("symbol") for unit in found][:1] == ["greeting::greet"], found
    symbol = op(url, "code.symbol", namespace=namespace, name="greet")["definitions"]
    assert [definition["path"] for definition in symbol] == ["greeting.py"], symbol
    edges = op(url, "code.callers", namespace=namespace, name="greet")["edges"]
    assert any(edge["from_symbol"].endswith("welcome") for edge in edges), edges


def enforced(url: str) -> None:
    """The server says its outbound host check refuses: `enforced`, and not `pending`,
    which it says while a live process runs no check or still lists endpoint hosts."""
    egress = op(url, "ops.capabilities").get("egress")
    assert egress == "enforced", f"ops.capabilities answers egress {egress!r}"


def health_refusals(url: str) -> list[str] | None:
    """What Health tells a caller with no token of the hour's calls to unlisted hosts,
    one sentence a problem; None when it did not answer."""
    with contextlib.suppress(OSError, http.client.HTTPException, ValueError, LookupError):
        status, said = answer(f"{url}/v1/health")
        if status == 200:
            problems = json.loads(said)["problems"]
            return [p["message"] for p in problems if p["code"] == "egress_refused"]
    return None


def ledger(since: float) -> list[tuple[str, int]]:
    """The hosts of the outbound host check's ledger rows written since `since`, each
    with its number of rows, read over http from the database `loom` of the ClickHouse
    the caller's variables name; the user and the password default as the server's do.
    A process writes a host it refuses one row a minute, however many calls it refused."""
    query = (
        "SELECT args['host'] AS host, count() FROM loom.agent_events WHERE org = '' "
        "AND kind = 'egress' AND ts >= fromUnixTimestamp({since:UInt32}) "
        "GROUP BY host ORDER BY host FORMAT TSV"
    )
    sent = {
        "user": os.environ.get("LOOM_CH_USER", "loom"),
        "password": os.environ.get("LOOM_CH_PASSWORD", "loomdev"),
        "param_since": int(since),
        "query": query,
    }
    clickhouse = f"http://{os.environ['LOOM_CH_HOST']}:{os.environ['LOOM_CH_PORT']}"
    status, said = answer(f"{clickhouse}/?{urllib.parse.urlencode(sent)}")
    assert status == 200, f"ClickHouse answered {status}: {said}"
    return [(host, int(rows)) for host, rows in (line.split("\t") for line in said.splitlines())]


def health_count(url: str, awaited: bool) -> list[str]:
    """What Health counts, asked again, for `HEALTH_WAIT_S` at most, while it does not
    answer and, when a count is `awaited`, while it counts none."""
    deadline = time.monotonic() + HEALTH_WAIT_S
    while (counted := health_refusals(url)) is None or (awaited and not counted):
        what = "does not answer" if counted is None else "counts no unlisted host"
        assert time.monotonic() < deadline, f"Health {what}"
        time.sleep(POLL_S)
    return counted


def nothing_refused(url: str, since: float | None) -> None:
    """Before the check's own refused call Health counts no unlisted host, and the
    ledger of a server from source holds no row since `since`, the run's start: the one
    host counted afterwards is then that call's, not a sender's of Loom to the same
    host. Health is asked late enough that its answer comes from a read of the rows made
    after the last step; an answer that counts a host fails at once."""
    time.sleep(HEALTH_READ_S)
    counted = health_count(url, awaited=False)
    assert counted == [], f"Health counts {counted} before the refused call"
    if since is not None:
        rows = ledger(since)
        assert rows == [], f"the ledger holds {rows} before the refused call"


def refused_and_counted(url: str, since: float | None) -> None:
    """A webhook to `UNLISTED` is refused by the outbound host check, and Health, read
    after that refusal's row, counts one unlisted host. Health is asked again while it
    counts none or does not answer, and what it then counts must be that one. The ledger
    of a server from source holds one row since `since`: the row one refused call
    writes."""
    hook = {"namespace": NAMESPACE, "secret_ref": SECRET_REF, "url": f"https://{UNLISTED}/hook"}
    status, said, _ = call(url, "webhook.register", **hook)
    refusal = f"{UNLISTED} is not on the outbound host allowlist"
    assert status == 422 and refusal in said, f"webhook.register answered {status}: {said}"
    time.sleep(HEALTH_READ_S)
    counted = health_count(url, awaited=True)
    assert counted == [ONE_HOST], f"Health counts {counted}"
    if since is not None:
        rows = ledger(since)
        assert rows == [(UNLISTED, 1)], f"the ledger holds {rows} after the refused call"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", choices=("source", "lite"), required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--fence-gid", type=int)
    args = parser.parse_args()
    from_source = args.server == "source"
    if from_source and not (os.environ.get("LOOM_CH_HOST") and os.environ.get("LOOM_CH_PORT")):
        parser.error("--server source needs LOOM_CH_HOST and LOOM_CH_PORT set")
    if from_source and (unread := [name for name in UNREAD if name in os.environ]):
        rows = "--server source reads its rows from the database loom over http"
        parser.error(f"{rows}: unset {' and '.join(unread)}")
    if args.fence_gid is not None:
        in_group(args.fence_gid, os.getpid())
    # Resolved: a path is added as written under the listed directory as the server holds it.
    work = args.work.resolve()
    work.mkdir(parents=True)
    repo = fixture(work / "src")
    launch = source() if from_source else lite(work / "lite.json")
    # The start of the ledger read: only a server from source keeps its ledger where
    # this script reads it.
    since = time.time() if from_source else None
    with served(launch, work, args.models.expanduser().resolve()) as (url, pid):
        if args.fence_gid is not None:
            in_group(args.fence_gid, pid)
        memories_and_documents(url)
        namespace = added_by_path(url, repo)
        first_index(url, namespace)
        code_answers(url, namespace)
        nothing_refused(url, since)
        enforced(url)
        refused_and_counted(url, since)
    print(
        f"PASS no network ({args.server}): memories, documents and a checkout added by "
        f"path are found, {UNLISTED} is refused and no refused call is counted before it"
    )


if __name__ == "__main__":
    main()
