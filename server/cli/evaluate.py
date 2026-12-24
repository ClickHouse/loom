"""`loom evaluate memory`: the team memory walkthrough, run against a server and checked.

Each step is one claim of `docs/guides/evaluate-team-memory.md`: the calls that prove it, and
a line that says `pass`, `FAIL` or `skip`. The run writes only in namespaces it makes and
removes them at the end. No step calls a model. The numbered steps match keys and words
exactly, so they pass with any embedder; the control passes on the server's own abstain rule,
which reads the embedder's scores.

Part two (`--part-two`) commits a change to a repository of its own and waits for the workers
to mark the memory that names the code. It registers the repository in the server's stores by
its path, so it runs beside the server: in its container.

Every HTTP call goes through `_get_json` / `_post_json`, so the unit tests swap them
(`tests/unit/test_cli_evaluate.py`).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from server.cli._ch import ClickHouseUnreachable, reads, run_connected, run_control_connected
from server.cli._client import (
    add_client_options,
    answered_detail,
    connect,
    count_notes,
    detail_line,
    get_json,
    not_signed_in,
    post_op,
    printed_command,
    refused_for_agent,
    run_notes,
    server_shown,
    session_words,
)
from server.cli.demo import explain_http, resolve_identity
from server.cli.okf import register_okf_cli
from server.observability.instance import LITE_LABEL_PREFIX, instance_label
from server.settings import settings

KEY = "payments/retry-policy"
FILE = "src/retry.py"
TEXT = "retry_delay() in src/retry.py waits {} seconds between attempts."
WAS, NOW, OTHER = TEXT.format(2), TEXT.format(5), TEXT.format(9)
QUESTION = "how long does retry_delay wait"
UNANSWERED = "what is the wifi password of the Lisbon office"
SOURCE = "def retry_delay(attempt: int) -> int:\n    return {}\n"
# An erasure walks every table that can hold memory content.
ERASE_TIMEOUT_S = 300.0  # not a setting: this command's own patience
POLL_S = 10.0  # not a setting: how often this command reads the memory's code state
# not a setting: this command's own patience past what the worker settings account for (the
# ingest and link intervals, and the link pass's lag behind the newest write), in its first
# wait (clone, index and link) and in its second (index and link of the change)
WORK_S = 180
NOT_BESIDE_THE_SERVER = (
    "Part two needs to run in Loom's container: "
    'docker compose --project-directory "$HOME/.loom" exec loom loom evaluate memory --part-two'
)
NOT_UNDER_LITE = (
    "Part two does not run under Loom Lite: it opens the stores beside the running server, "
    "and chDB lets one process open them."
)
# Step 6's claim. Step 6 writes the copy after the run read its namespace. A Standard token
# is a bot's, whose write carries the label of what its token read, so its copy is stored
# apart from the rows of the namespace it names.
IMPORTED = (
    "loom import exits 0; on a server with sign-in, under a person's token: your sign-in, a "
    '"My coding agent" token or one from loom mint-token --user-token'
)

# The tests replace these module names with a scripted server.
_get_json = get_json
_post_json = post_op
_sleep = time.sleep
_monotonic = time.monotonic


class Failed(Exception):
    """A step's claim does not hold: what it expected, and what the server answered."""

    def __init__(self, expected: str, got: object) -> None:
        super().__init__(expected)
        self.expected = expected
        self.got = " ".join(str(got).split())[:200]


def _want(holds: bool, expected: str, got: object) -> None:
    if not holds:
        raise Failed(expected, got)


@dataclass(frozen=True)
class Step:
    n: int  # 0: the control
    title: str
    status: Literal["pass", "fail", "skip"]
    expected: str = ""
    got: str = ""
    note: str = ""


@dataclass(frozen=True)
class Check:
    n: int
    title: str
    # Raises `Failed`; answers what a passing line adds to the title.
    prove: Callable[[Run], str]
    needs: int = 0  # the step whose result this one reads
    note: str = ""


@dataclass
class Run:
    base_url: str
    token: str
    org: str
    namespace: str
    made: list[str] = field(default_factory=list)  # the namespaces registered
    version: int = 0  # of the memory's first text
    checkout: Path | None = None  # part two's repository
    registered: bool = False  # the server's stores list `checkout`

    @property
    def copy(self) -> str:
        """Where the export is read back: beside the exported rows it would prove nothing."""
        return f"{self.namespace}-copy"

    @property
    def code(self) -> str:
        return f"code-{self.namespace}"

    @property
    def by_hand(self) -> str:
        """How a person removes part two's repository: no clean-up takes it."""
        return (
            f"Remove {self.code} on the dashboard's Repositories page, then delete {self.checkout}."
        )

    def call(self, op: str, *, timeout: float = 90.0, **body: Any) -> tuple[int, dict[str, Any]]:
        """The status of `op` and its answer."""
        body = {"org": self.org, **body}
        status, out = _post_json(self.base_url, op, body, self.token, timeout=timeout)
        if status == 200:
            count_notes(out)
        return status, out

    def post(self, op: str, **body: Any) -> dict[str, Any]:
        """The answer of `op` in the run's namespace, unless `body` names another; a status
        that is not 200 fails the step."""
        status, out = self.call(op, **{"namespace": self.namespace, **body})
        _want(status == 200, f"{op} answers 200", _refusal(status, out))
        return out

    def register(self, namespace: str) -> tuple[int, dict[str, Any]]:
        """`namespace.register` for a name of this run. The kind lets the idle clean-up erase
        what a killed run leaves."""
        status, out = self.call(
            "namespace.register",
            namespace=namespace,
            kind="bench",
            traffic_class="bench",
            description="loom evaluate memory; safe to delete",
            # No owner: the token that registers it is its admin, and a server that requires
            # a token refuses an owner who is nobody in the org.
            owner_email="",
        )
        if status == 200:
            self.made.append(namespace)
        return status, out


def _refusal(status: int, out: dict[str, Any]) -> str:
    return detail_line(status, "", answered_detail(out)) if status else "no answer"


def _code(out: dict[str, Any]) -> str:
    detail = answered_detail(out)
    return str(detail.get("code") or "") if isinstance(detail, dict) else ""


# ---- part one ------------------------------------------------------------------


def _recorded(run: Run) -> str:
    out = run.post(
        "memory.set",
        agent="agent-a",
        memory_key=KEY,
        value=WAS,
        memory_type="semantic",
        pinned=True,
        files=[FILE],
        source_trace="manual:evaluate",
    )
    stored = {name: out.get(name) for name in ("status", "pinned")}
    _want(stored == {"status": "active", "pinned": True}, "an active, pinned memory", stored)
    run.version = int(out["version"])
    return ""


def _results(run: Run, query: str) -> tuple[list[dict[str, Any]], bool]:
    """The entries `memory.search` answers and whether it abstains. It names no `agent`,
    which would read that agent's own memories alone, and names the scope, since a server's
    default can be every namespace the caller owns."""
    out = run.post("memory.search", query=query, namespace_scope="this")
    results = out.get("results")
    if not isinstance(results, list):
        raise Failed("an answer with `results`", f"the fields {sorted(out)}")
    return results, bool(out.get("abstain"))


def _found(run: Run) -> str:
    results, _ = _results(run, QUESTION)
    keys = [r.get("memory_key") for r in results]
    _want(keys[:1] == [KEY], f"memory.search answers {KEY} first", keys)
    hits = run.post("memory.for_file", path=FILE).get("hits") or []
    keys = [h.get("memory_key") for h in hits]
    _want(KEY in keys, f"memory.for_file answers {KEY}", keys)
    return ""


def _superseded(run: Run) -> str:
    run.post("memory.update", agent="agent-a", memory_key=KEY, value=NOW)
    results, _ = _results(run, QUESTION)
    texts = [str(r.get("content_excerpt")) for r in results]
    only_new = "5 seconds" in "".join(texts[:1]) and "2 seconds" not in "".join(texts)
    _want(only_new, "the first result says 5 seconds and none says 2 seconds", texts)
    pinned = run.post("memory.get", memory_key=KEY).get("pinned")
    _want(pinned is True, "the memory is still pinned", f"pinned {pinned}")
    return ""


def written_at(version: int) -> str:
    """The instant of a memory's version, as `known_as_of` takes it. A version counts
    nanoseconds: a float would round the microsecond the first text was written in."""
    seconds, nanoseconds = divmod(version, 10**9)
    at = datetime.fromtimestamp(seconds, UTC).replace(microsecond=nanoseconds // 1000)
    return at.isoformat()


def _believed_before(run: Run) -> str:
    then = run.post("memory.get", memory_key=KEY, known_as_of=written_at(run.version))
    _want(then.get("value") == WAS, WAS, then.get("value"))
    # A call with a token names the writer whose versions it asks for.
    rows = run.post("memory.history", agent="agent-a", memory_key=KEY).get("rows") or []
    # Newest first, so each text keeps the time it was first written.
    first = {r.get("value"): str(r.get("written_at") or "") for r in rows}
    _want(list(first) == [NOW, WAS] and all(first.values()), "both texts, each with its time", rows)
    return f' "waits 2 seconds", from {first[WAS][11:19]} to {first[NOW][11:19]} UTC'


def _guarded(run: Run) -> str:
    before = run.post("memory.get", memory_key=KEY).get("value")
    status, out = run.call(
        "memory.set", namespace=run.namespace, agent="agent-b", memory_key=KEY, value=OTHER
    )
    refused = status == 409 and _code(out) == "PINNED_CONFLICT"
    _want(refused, "409 PINNED_CONFLICT", _refusal(status, out))
    after = run.post("memory.get", memory_key=KEY).get("value")
    _want(after == before, str(before), after)
    return " (409 PINNED_CONFLICT)"


def _shipped(run: Run, *argv: str, expected: str = "") -> None:
    """`loom <argv>`, the shipped command, with this run's token. What it prints is shown
    only when it fails, after `expected` (by default `loom <command> exits 0`)."""
    parser = argparse.ArgumentParser(prog="loom")
    register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(argv)
    args.token = run.token
    printed = io.StringIO()
    with redirect_stdout(printed), redirect_stderr(printed):
        try:
            code = args.func(args)
        except SystemExit as e:
            code = e.code
    expected = expected or f"loom {argv[0]} exits 0"
    _want(code == 0, expected, f"exit {code}: {printed.getvalue()}")


def _portable(run: Run) -> str:
    def kept(namespace: str) -> dict[str, Any]:
        # The writer's own row: a second row of the key is no part of the claim.
        out = run.post("memory.get", namespace=namespace, agent="agent-a", memory_key=KEY)
        return {name: out.get(name) for name in ("value", "pinned", "files")}

    status, out = run.register(run.copy)
    _want(status == 200, f"{run.copy} is registered", _refusal(status, out))
    server = ("--org", run.org, "--server-url", run.base_url)
    with tempfile.TemporaryDirectory(prefix="loom-evaluate-") as bundle:
        _shipped(run, "export", *server, "--namespace", run.namespace, "--out", bundle)
        _shipped(run, "lint", bundle)
        _shipped(run, "import", bundle, *server, "--namespace", run.copy, expected=IMPORTED)
    exported, read_back = kept(run.namespace), kept(run.copy)
    same = exported == read_back and read_back["pinned"] is True and read_back["files"] == [FILE]
    _want(same, str({**exported, "pinned": True, "files": [FILE]}), read_back)
    return ""


def _control(run: Run) -> str:
    results, abstains = _results(run, UNANSWERED)
    _want(
        abstains or not results, "no result, or `abstain`", [r.get("memory_key") for r in results]
    )
    return ""


PART_ONE = (
    Check(1, f"Agent A recorded a pinned decision about {FILE}", _recorded),
    Check(2, "Agent B found it by search and by opening the file", _found, needs=1),
    Check(3, "The decision changed, and recall returns only the new one", _superseded, needs=1),
    Check(4, "What did we believe before?", _believed_before, needs=1),
    Check(
        5,
        "Another agent's write to the pinned key was refused",
        _guarded,
        needs=1,
        note="A plain write cannot replace a pinned memory. To stop agents changing what a "
        "person pinned, turn on Protected memories in a namespace where people sign in.",
    ),
    Check(
        6,
        "Exported to Markdown and read back: text, pin and file link are the same",
        _portable,
        needs=1,
    ),
    Check(0, 'Control: a question no memory answers got "nothing found"', _control),
)


# ---- part two ------------------------------------------------------------------


def _not_beside_the_server(run: Run, health: dict[str, Any]) -> str:
    """Why part two cannot run here, '' when it can. Nothing is written. Under Loom Lite
    (this shell's `LOOM_STORAGE=chdb`, or a server that `loom lite` labelled `lite:<port>`)
    it never can: it opens the server's stores in this process."""
    if settings.storage == "chdb" or str(health.get("instance_label") or "").startswith(
        LITE_LABEL_PREFIX
    ):
        return NOT_UNDER_LITE
    root = Path(settings.code_repos_root).absolute()
    held = root if root.exists() else root.parent
    if health.get("instance_label") != instance_label() or not os.access(held, os.W_OK | os.X_OK):
        return NOT_BESIDE_THE_SERVER
    # With self-service off the server does not read the registry part two writes to.
    for name in ("code_ingest_enabled", "code_self_service_enabled", "memory_code_links_enabled"):
        if not getattr(settings, name):
            return (
                "Part two needs `LOOM_CODE_INGEST_ENABLED`, `LOOM_CODE_SELF_SERVICE_ENABLED` and "
                f"`LOOM_MEMORY_CODE_LINKS_ENABLED` on; `LOOM_{name.upper()}` is off."
            )

    async def answers(_ch: object) -> None: ...

    try:
        # Not `run_connected`, which admits a process to the stores once: the step needs it.
        run_control_connected(answers, org_free=reads("checks that the stores answer"))
    except ClickHouseUnreachable:
        return NOT_BESIDE_THE_SERVER
    return ""


def _commit(checkout: Path, seconds: int) -> str:
    """Write the function that waits `seconds`, commit it and answer the commit."""
    from server.code.app.index.gitrepo import auth_env

    def git(*args: str) -> str:
        who = ("-c", "user.name=loom", "-c", "user.email=evaluate@loom.invalid")
        done = subprocess.run(
            ["git", *who, *args],
            cwd=checkout,
            env=auth_env(remote=str(checkout)),
            capture_output=True,
            text=True,
            timeout=30,
        )
        _want(done.returncode == 0, f"git {args[0]} exits 0", done.stderr)
        return done.stdout.strip()

    if not (checkout / FILE).exists():
        (checkout / FILE).parent.mkdir(parents=True)
        git("init", "-q", "-b", "main")
    (checkout / FILE).write_text(SOURCE.format(seconds))
    git("add", FILE)
    git("commit", "-qm", f"Wait {seconds} seconds")
    return git("rev-parse", "HEAD")


def _until(run: Run, state: str, seconds: float) -> dict[str, Any]:
    """The memory's code link once it reads `state`, with a dot for each read before it."""
    deadline = _monotonic() + seconds
    try:
        while True:
            links = run.post("memory.get", namespace=run.code, memory_key=KEY).get("code") or [{}]
            link: dict[str, Any] = links[0]
            if link.get("state") == state:
                return link
            got = f"{link.get('state') or 'no link'} after {seconds:.0f} s"
            _want(_monotonic() < deadline, f"the memory's code reads {state}", got)
            print(".", end="", file=sys.stderr, flush=True)
            _sleep(POLL_S)
    finally:
        print(file=sys.stderr)


def _code_changed(run: Run) -> str:
    from server.code.app.index.entry_paths import physical
    from server.code.app.repo_admin import register_local_checkout

    checkout = run.checkout = Path(physical(settings.code_repos_root)) / run.code
    head = _commit(checkout, 2)
    run_connected(
        lambda _ch: register_local_checkout(
            run.org,
            run.code,
            repo=f"loom/{run.namespace}",  # one entry of a repository's branch at a time
            path=str(checkout),
            branch="main",
            head=head,
        ),
        orgs=(run.org,),
    )
    run.registered = True
    run.post("memory.set", namespace=run.code, agent="agent-a", memory_key=KEY, value=WAS)
    ingest = settings.code_ingest_interval_seconds
    links = settings.memory_code_links_interval_seconds + settings.memory_code_links_settle_seconds
    _until(run, "fresh", 2 * ingest + links + WORK_S)
    head = _commit(checkout, 5)
    since = _until(run, "changed", ingest + links + WORK_S).get("changed_since")
    _want(since == head, f"changed since {head}", since)
    hits = run.post("memory.for_file", namespace=run.code, path=FILE).get("hits") or []
    states = [h.get("code_state") for h in hits if h.get("memory_key") == KEY]
    _want(states == ["changed"], "memory.for_file reads changed", states)
    return f" since {head[:7]}"


PART_TWO = (Check(7, "The code changed, and the memory reads Code changed", _code_changed),)


# ---- the run -------------------------------------------------------------------


def walk(run: Run, checks: Sequence[Check]) -> Iterator[Step]:
    """The step of each check, in order, as it ends. A failed one stops no other, except
    those that need its result."""
    passed = {0}
    for c in checks:
        if c.needs not in passed:
            yield Step(c.n, c.title, "skip", got=f"needs step {c.needs}")
            continue
        try:
            title = c.title + c.prove(run)
        except Failed as e:
            yield Step(c.n, c.title, "fail", e.expected, e.got)
        # `run_connected` refuses with a SystemExit: an org not held, no ClickHouse.
        except (Exception, SystemExit) as e:  # noqa: BLE001 — the other steps and the removal run
            yield Step(c.n, c.title, "fail", "an answer the step can read", repr(e)[:200])
        else:
            passed.add(c.n)
            yield Step(c.n, title, "pass", note=c.note)


def _erased(run: Run, namespace: str) -> bool:
    status, out = run.call(
        "erasure.request",
        timeout=ERASE_TIMEOUT_S,
        scope_type="namespace",
        scope_value=namespace,
        requester="loom evaluate memory",
    )
    # A directory row left active is what the idle clean-up finds the rest by.
    if status != 200 or out.get("status") != "completed":
        return False
    return run.call("namespace.delete", namespace=namespace)[0] == 200


def remove(run: Run) -> list[str]:
    """Erase what the run made; for what is left, a line that says how to remove it."""
    lines = []
    if left := [ns for ns in run.made if not _erased(run, ns)]:
        words = ["loom", "namespaces-gc", "--org", run.org, "--include-registered"]
        words += ["--idle-hours", "0", "--erase"]
        words += [word for ns in left for word in ("--namespace", ns)]
        lines.append(f"Not removed. To remove it: {printed_command(words)}")
    if run.checkout:
        status, out = run.call("code.repo.remove", namespace=run.code, confirm=run.code)
        # NOT_A_REPO for a registered repository: the server has not read the registry.
        if status == 200 or (not run.registered and _code(out) == "NOT_A_REPO"):
            shutil.rmtree(run.checkout, ignore_errors=True)
        else:
            why = _refusal(status, out)
            lines.append(f"Not removed: the repository {run.code} ({why}). {run.by_hand}")
    return lines


def _cannot_start(args: argparse.Namespace, run: Run) -> str:
    """Registers the run's namespace, its first write. Why it could not, '' when it did."""
    status, health = _get_json(f"{run.base_url}/v1/health", run.token)
    if status != 200:
        return explain_http("GET /v1/health", status, health, run.base_url)
    if args.part_two and (line := _not_beside_the_server(run, health)):
        return line
    status, out = run.register(run.namespace)
    if status == 401:
        return not_signed_in(args)
    if status == 403:
        return (
            "This token cannot create a namespace. Use a token of an organization admin, or "
            "run the command in the container."
        )
    return "" if status == 200 else f"namespace.register: {_refusal(status, out)}"


def _shown(step: Step) -> str:
    number = f"{step.n} " if step.n else ""
    if step.status == "skip":
        return f"skip  {number}{step.got}"
    if step.status == "fail":
        under = (f"expected: {step.expected}", f"got: {step.got}")
        return "\n        ".join((f"FAIL  {number}{step.title}", *under))
    lines = [f"pass  {number}{step.title}"]
    indent = " " * 8
    lines += textwrap.wrap(step.note, 92, initial_indent=indent, subsequent_indent=indent)
    return "\n".join(lines)


@run_notes()
def _cmd_evaluate_memory(args: argparse.Namespace) -> int:
    token, source = connect(args)
    if refused_for_agent(source):
        return 2
    org, _, _ = resolve_identity(args, token, args.server_url)
    run = Run(args.server_url, token, org, f"evaluate-{secrets.token_hex(4)}")
    if why := _cannot_start(args, run):
        print(why, file=sys.stderr)
        return 2
    # Under --json standard output holds the one object.
    text = sys.stderr if args.json else sys.stdout
    fate = "kept" if args.keep else "removed at the end"
    where = f"{run.org}/{run.namespace}, {fate}"
    print(f"Loom memory evaluation on {server_shown(run.base_url)} ({where})", file=text)
    if args.part_two:
        print("Part two waits for the server's workers, usually 5 to 8 minutes.", file=text)
    started = _monotonic()
    steps: list[Step] = []
    left: list[str] = []
    try:
        for step in walk(run, PART_ONE + PART_TWO if args.part_two else PART_ONE):
            steps.append(step)
            print(_shown(step), file=text, flush=True)
        took = _monotonic() - started
    finally:
        # On Ctrl-C too.
        if not args.keep:
            print("Removing what the run made takes up to a minute.", file=text, flush=True)
            left = remove(run)
            for line in left:
                print(line, file=sys.stderr)
    passed = sum(step.status == "pass" for step in steps)
    summary = f"{passed} of {len(steps)} passed in {took:.0f} s."
    if args.keep:
        summary += f" Kept: {', '.join([*run.made, *([run.code] if run.checkout else [])])}."
        summary += f" {run.by_hand}" if run.checkout else ""
    elif passed == len(steps) and not args.part_two:
        again = printed_command(["loom", "evaluate", "memory"], session_words(args), ["--part-two"])
        summary += f" Part two follows a code change: {again}"
    print(summary, file=text)
    if args.json:
        shown = [{k: v for k, v in asdict(step).items() if k != "note"} for step in steps]
        counts = {"passed": passed, "failed": len(steps) - passed}
        removed = not (args.keep or left)
        print(
            json.dumps(
                {"server": server_shown(run.base_url), "steps": shown, **counts, "removed": removed}
            )
        )
    return 0 if passed == len(steps) else 1


def register_evaluate_cli(sub: Any) -> None:
    p = sub.add_parser(
        "evaluate",
        help="Run a walkthrough against a Loom server and check each step's claim.",
    )
    what = p.add_subparsers(dest="subcommand", required=True, metavar="WHAT")
    memory = what.add_parser(
        "memory",
        help="Team memory: two agents share, change and protect one decision, in a throwaway "
        "namespace removed at the end. Needs no model key. Exit 1 when a step failed, 2 when "
        "the run could not start.",
    )
    add_client_options(memory)
    memory.add_argument("--org", default=None, help="Org (default: the token's, else dev)")
    memory.add_argument(
        "--part-two",
        action="store_true",
        help="Then change code a memory names and wait until the memory says so, usually 5 to "
        "8 minutes. Runs in the server's container",
    )
    memory.add_argument(
        "--keep", action="store_true", help="Leave the namespaces, and print their names"
    )
    memory.add_argument("--json", action="store_true", help="One JSON object on standard output")
    memory.set_defaults(func=_cmd_evaluate_memory, namespace=None)
