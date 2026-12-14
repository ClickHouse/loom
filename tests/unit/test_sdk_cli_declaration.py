"""When the SDK's `loom` commands declare session protection: the rule's table, the
capsule a declaring command holds and removes, the hint an undeclared call prints, and
that every command's agent takes the options."""

from __future__ import annotations

import ast
import io
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx
import loom
import pytest
from loom import cli, cli_declaration
from loom.cli_declaration import WITHHELD_HINT
from loom.session_protection import SessionProtection, SessionProtectionUnavailable
from loom.transport import Transport

from server.cli import _client
from tests.unit.cli_declaration_cases import CASES, HINT

HEADER = "X-Loom-Session-Protection"
VARIABLES = (
    "LOOM_SESSION_PROTECTION",
    "LOOM_CLIENT_ID",
    "LOOM_WORKLOAD_TOKEN",
    "LOOM_WORKLOAD_TOKEN_FILE",
)
SCOPE = ["--org", "acme", "--namespace", "docs"]
GET = ["call", "memory.get", "memory_key=k", *SCOPE]
ACCOUNTS = ["call", "knowledge.source.worker_accounts", *SCOPE]
REFUSAL = {"detail": {"code": "SESSION_PROTECTION_REQUIRED", "message": "not declared"}}
NO_STATE = (
    "This call declared no session protection: its state could not be created on this machine."
)


class Stream(io.StringIO):
    """A text stream that answers `isatty()` as told."""

    def __init__(self, terminal: bool) -> None:
        super().__init__()
        self.terminal = terminal

    def isatty(self) -> bool:
        return self.terminal


class Server:
    """Every request a command sends, each answered `status` with `body` (or with `page`,
    an HTML body, when set), and what the temporary directory held while the request was
    served."""

    def __init__(self, scratch: Path) -> None:
        self.status, self.body = 200, {"ok": True}
        self.page = b""
        self.scratch = scratch
        self.requests: list[httpx.Request] = []
        self.held: list[list[Path]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.held.append(sorted(self.scratch.iterdir()))
        if self.page:
            return httpx.Response(
                self.status, content=self.page, headers={"content-type": "text/html"}
            )
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The directory `tempfile` creates in, empty, so a capsule left behind shows."""
    directory = tmp_path / "scratch"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scratch: Path) -> Server:
    """A scripted server behind every transport, reached with a static token."""
    for name in ("LOOM_BASE_URL", "LOOM_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_API_KEY", "k")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    fake = Server(scratch)
    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(fake)
        kw.pop("http2", None)
        return real(*args, **kw)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return fake


def _streams(
    monkeypatch: pytest.MonkeyPatch, out: bool, err: bool = False, env: dict[str, str] | None = None
) -> Stream:
    """Standard output and error replaced, each a terminal or not, and only `env` of the
    variables a declaration reads; answers standard error."""
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    stderr = Stream(err)
    monkeypatch.setattr(sys, "stdout", Stream(out))
    monkeypatch.setattr(sys, "stderr", stderr)
    return stderr


@pytest.mark.parametrize(
    ("out", "err", "env", "expected"), [case[1:] for case in CASES], ids=[c[0] for c in CASES]
)
def test_loom_call_follows_the_table(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    out: bool,
    err: bool,
    env: dict[str, str],
    expected: bool,
) -> None:
    """Fails when the request `loom call` sends carries the declaration in a row that
    does not declare (a piped call, a workload agent, a value other than `v1`), or lacks
    it in a row that does."""
    _streams(monkeypatch, out, err, env)
    assert cli.main(GET) == 0
    assert [request.headers.get(HEADER) for request in server.requests] == [
        "v1" if expected else None
    ]


def test_the_two_parts_of_the_cli_share_one_rule_and_one_hint() -> None:
    """Fails when the SDK's copy of the rule or of the hint drifts from the server
    package's: one `loom` binary would then declare for some commands and not others."""
    for name, out, _err, env, expected in CASES:
        ours = cli_declaration.declares(env, Stream(out))
        theirs = _client.declares(env, Stream(out))
        assert ours is theirs is expected, name
    assert cli_declaration.declares({}, object()) is False  # type: ignore[arg-type]
    assert cli_declaration.HINT == _client.UNDECLARED_HINT == HINT


@pytest.mark.parametrize("status", [200, 403])
def test_the_capsule_directory_is_removed_at_exit(
    monkeypatch: pytest.MonkeyPatch, server: Server, scratch: Path, status: int
) -> None:
    """Fails when a declaring command holds no private capsule while it runs, or leaves
    its directory behind, after an answer or after a refusal."""
    if status == 403:
        server.status = status
        server.body = {"detail": {"code": "AUTH_INSUFFICIENT", "message": "no"}}
    _streams(monkeypatch, out=True)
    assert cli.main(GET) == (0 if status == 200 else 1)
    (directory,) = server.held[0]
    assert server.requests[0].headers[HEADER] == "v1"
    assert directory.name.startswith("loom-session-protection-")
    assert list(scratch.iterdir()) == []
    assert cli_declaration.agent_options() == {}


def test_the_capsule_is_private_and_goes_with_a_command_that_raises(
    monkeypatch: pytest.MonkeyPatch, scratch: Path
) -> None:
    """Fails when the capsule's directory is readable by another user, or stays after a
    command that ends in an exception `run` does not catch."""
    monkeypatch.setenv("LOOM_SESSION_PROTECTION", "v1")
    with pytest.raises(KeyboardInterrupt), cli_declaration.scope():
        options = cli_declaration.agent_options()
        capsule = options["session_protection"]
        assert options == {"session_protection": capsule, "declare_session_protection": True}
        assert not capsule.protected
        (directory,) = scratch.iterdir()
        assert capsule.base == directory
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        raise KeyboardInterrupt
    assert list(scratch.iterdir()) == []
    assert cli_declaration.agent_options() == {}


@pytest.mark.parametrize(
    ("argv", "status", "body", "code"),
    [
        (GET, 409, REFUSAL, 1),
        (ACCOUNTS, 200, {"status": "denied"}, 0),
        (["call", "knowledge.source.live", "name=wiki", *SCOPE], 200, {"status": "unavailable"}, 0),
        (
            ["call", "/v1/knowledge.source.worker_accounts", "--data", "{}"],
            200,
            {"status": "denied"},
            0,
        ),
    ],
    ids=[
        "a refused session-content call",
        "a denied worker call",
        "an unavailable live read",
        "a denied worker call by its path",
    ],
)
def test_an_undeclared_refusal_prints_the_hint(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    argv: list[str],
    status: int,
    body: dict[str, Any],
    code: int,
) -> None:
    """Fails when a call refused for want of a declaration ends without saying so, or
    when a call that declared is told it did not."""
    server.status, server.body = status, body
    stderr = _streams(monkeypatch, out=False)
    assert cli.main(argv) == code
    assert stderr.getvalue().splitlines()[-1] == HINT
    assert stderr.getvalue().count(HINT) == 1
    stderr = _streams(monkeypatch, out=True)
    assert cli.main(argv) == code
    assert "declared no session protection" not in stderr.getvalue()


@pytest.mark.parametrize(
    ("argv", "body"),
    [(ACCOUNTS, {"status": "ok"}), (ACCOUNTS, {"status": "stale"}), (GET, {"status": "denied"})],
    ids=["an answered worker call", "another worker status", "another operation's status"],
)
def test_an_undeclared_call_that_was_not_refused_for_it_prints_no_hint(
    monkeypatch: pytest.MonkeyPatch, server: Server, argv: list[str], body: dict[str, Any]
) -> None:
    """Fails when the hint follows an answer the declaration had no part in."""
    server.body = body
    stderr = _streams(monkeypatch, out=False)
    assert cli.main(argv) == 0
    assert stderr.getvalue() == ""


def test_a_withheld_answer_says_why_and_how_to_run_undeclared(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    """Fails when a declaring command whose capsule withheld an answer it could not
    check (a proxy's error page) ends without saying that it was withheld and how to run
    without a declaration, or when a command that did not declare is told so."""

    async def no_wait(*_args: Any) -> float:
        return 0.0

    monkeypatch.setattr(Transport, "_backoff", staticmethod(no_wait))
    server.status, server.page = 502, b"<html>bad gateway</html>"
    stderr = _streams(monkeypatch, out=True)
    assert cli.main(GET) == 1
    assert stderr.getvalue().splitlines() == [
        "loom call: Session protection state could not be confirmed",
        WITHHELD_HINT,
    ]
    assert len(server.requests) == 1
    stderr = _streams(monkeypatch, out=False)
    assert cli.main(GET) == 1
    assert stderr.getvalue().splitlines() == [
        "loom call: [BACKEND_UNAVAILABLE] <html>bad gateway</html>"
    ]
    # The undeclared command reads the status and retries it.
    assert len(server.requests) > 2


@pytest.mark.parametrize("cause", ["no private files", "a directory others read"])
def test_a_machine_that_cannot_keep_a_capsule_does_not_declare(
    monkeypatch: pytest.MonkeyPatch, server: Server, scratch: Path, cause: str
) -> None:
    """Fails when a command at a terminal declares without a capsule to keep the
    promise, or does not say why it sent no declaration."""
    if cause == "no private files":

        def refuse(**_kw: Any) -> SessionProtection:
            raise SessionProtectionUnavailable()

        monkeypatch.setattr(SessionProtection, "create", refuse)
    else:
        made = tempfile.mkdtemp

        def shared(**kw: Any) -> str:
            directory = made(**kw)
            Path(directory).chmod(0o755)
            return directory

        monkeypatch.setattr(tempfile, "mkdtemp", shared)
    server.body = {"status": "denied"}
    stderr = _streams(monkeypatch, out=True)
    assert cli.main(ACCOUNTS) == 0
    assert HEADER not in server.requests[0].headers
    assert stderr.getvalue().splitlines() == [NO_STATE]
    assert list(scratch.iterdir()) == []


def test_every_command_that_builds_an_agent_passes_the_options() -> None:
    """Fails when a command of the SDK's CLI builds an agent without
    `**agent_options()`: at a terminal that command alone would send no declaration."""
    built: list[str] = []
    bare: list[str] = []
    for path in sorted(Path(loom.__file__).parent.glob("cli*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if name not in ("Agent", "SyncAgent"):
                continue
            where = f"{path.name}:{node.lineno}"
            built.append(where)
            spread = [
                keyword.value
                for keyword in node.keywords
                if keyword.arg is None and isinstance(keyword.value, ast.Call)
            ]
            if not any(getattr(call.func, "id", "") == "agent_options" for call in spread):
                bare.append(where)
    # `call`, `token`, `connect` and `pointers`, and the four command modules' sessions.
    assert len(built) >= 8
    assert bare == []


def _printed() -> str:
    """What the command wrote on the standard output `_streams` put in place."""
    out = sys.stdout
    assert isinstance(out, Stream)
    return out.getvalue()


@pytest.mark.parametrize(
    ("out", "env"),
    [(True, {}), (False, {"LOOM_SESSION_PROTECTION": "v1"})],
    ids=["at a terminal", "piped on a host that declares"],
)
def test_list_reads_the_catalogue_at_a_terminal_without_declaring(
    monkeypatch: pytest.MonkeyPatch, server: Server, out: bool, env: dict[str, str]
) -> None:
    """Fails when `loom call --list` declares: the operation list is a JSON list, which a
    declaring command's capsule withholds, so the server's list would never be printed
    where a command declares. Fails too when a control character of a served name or role
    reaches a terminal as sent, or is written out in a pipe."""
    server.body = [
        {"name": "memory.get", "required_role": "VIEWER"},
        {"name": "zeta.\x1b[31mred", "required_role": "AD\x1bMIN"},
    ]
    stderr = _streams(monkeypatch, out, env=env)
    assert cli.main(["call", "--list"]) == 0
    name, role = ("zeta.\\x1b[31mred", "ad\\x1bmin") if out else ("zeta.\x1b[31mred", "ad\x1bmin")
    assert _printed() == (
        f"{'memory.get':<40} viewer\n{name:<40} {role}  not in this SDK: call it as /v1/{name}\n"
    )
    assert [request.url.path for request in server.requests] == ["/v1/operations"]
    assert HEADER not in server.requests[0].headers
    assert server.held == [[]] and stderr.getvalue() == ""


def test_op_help_at_a_terminal_declares_as_any_call(
    monkeypatch: pytest.MonkeyPatch, server: Server, scratch: Path
) -> None:
    """Fails when the read of an op's reference is the one call of `loom call` that sends
    no declaration at a terminal, or when a declared read's text is not printed. Fails
    too when a control character of the served text reaches a terminal as sent, when a tab
    or a line end of it is written out there, or when a pipe gets other than the served
    text."""
    text = "## `memory.get`\n\nRead one memory.\n\n\tmemory_key\t\x1b[31mtext\n"
    server.body = {"available": True, "found": True, "path": "p.md", "text": text}
    stderr = _streams(monkeypatch, out=True)
    assert cli.main(["call", "memory.get", "--help"]) == 0
    assert [request.url.path for request in server.requests] == ["/v1/help.get"]
    assert server.requests[0].headers[HEADER] == "v1"
    assert _printed() == "## `memory.get`\n\nRead one memory.\n\n\tmemory_key\t\\x1b[31mtext\n"
    assert stderr.getvalue() == "" and list(scratch.iterdir()) == []
    stderr = _streams(monkeypatch, out=False)
    assert cli.main(["call", "memory.get", "--help"]) == 0
    assert _printed() == text and stderr.getvalue() == ""


def test_op_help_a_capsule_withholds_gives_the_installed_table(
    monkeypatch: pytest.MonkeyPatch, server: Server, scratch: Path
) -> None:
    """Fails when a reference the capsule could not check is printed, when the command
    fails instead of printing the installed table, or when its capsule is left behind."""
    server.body = ["WITHHELD"]
    stderr = _streams(monkeypatch, out=True)
    assert cli.main(["call", "memory.set", "--help"]) == 0
    printed = _printed()
    assert printed.splitlines()[:2] == [
        "memory.set",
        "POST /v1/memory.set (role writer, idempotent)",
    ]
    assert "WITHHELD" not in printed + stderr.getvalue()
    assert stderr.getvalue() == (
        "loom call: the server's reference for memory.set could not be read (Session "
        "protection state could not be confirmed); this is the installed SDK's table\n"
    )
    assert len(server.requests) == 1 and server.requests[0].headers[HEADER] == "v1"
    assert list(scratch.iterdir()) == []
