"""A live source's credential reaches `loom live source add` and `rotate` only from a file,
standard input or a named variable: written as an argument in any form it exits 2 with
nothing sent and the value in no output or log line, a credential that cannot be read is
refused naming its option, never its argument or the value, and the call ledger's
projection of the body sent holds no credential."""

from __future__ import annotations

import io
import json
import logging
import shlex
from pathlib import Path
from typing import Any

import pytest
from loom import cli, cli_secrets

from server.live.api.models_sources import LiveSourceAddInput, LiveSourceRotateInput
from server.observability.event_args import project_args
from tests.unit.docs_cli import ScriptedServer, Wire, wiring

CANARY = "s3cret-canary-7f3a"
# A padded base64 value: its text before the padding reads as a field's name.
PADDED = "Zm9vYmFyYmF6=="
ADD, ROTATE = "live.source.add", "live.source.rotate"
CHECKS = [
    {"item": 1, "code": "host", "ok": True, "sentence": "The host answers."},
    {
        "item": 5,
        "code": "readonly",
        "ok": False,
        "sentence": "The user can write.",
        "statement": "REVOKE INSERT ON logs.* FROM loom_reader",
        "subject": "logs.events",
    },
]


@pytest.fixture
def wired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> Wire:
    caplog.set_level(logging.DEBUG)
    monkeypatch.delenv("LIVE_PW", raising=False)
    return wiring(monkeypatch, tmp_path)


def _row(**over: Any) -> dict[str, Any]:
    return {
        "name": "ev",
        "source_id": "src_1",
        "engine": "clickhouse",
        "credential_mode": "service",
        "generation": 1,
        "check_state": "ready",
        "serving": "ready",
        **over,
    }


def _server(*replies: Any) -> ScriptedServer:
    return ScriptedServer(live_source_add=list(replies), live_source_rotate=list(replies))


def _live(capsys: pytest.CaptureFixture[str], verb: str, *args: str) -> tuple[int, str, str]:
    """Run `loom live source <verb>` for source `ev`; its exit code, output and error,
    whether the parser or the command ended it."""
    words = ["live", "source", verb, "--namespace", "analytics", "--org", "acme", "--name", "ev"]
    try:
        code = cli.main([*words, *args])
    except SystemExit as e:
        code = int(e.code or 0)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _stdin(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))


def _shown_nowhere(out: str, err: str, caplog: pytest.LogCaptureFixture) -> bool:
    shown = (out, err, caplog.text)
    return not any(value in text for value in (CANARY, PADDED.rstrip("=")) for text in shown)


ON_THE_COMMAND_LINE = [
    ["--engine", "clickhouse", "--credential", CANARY],
    [f"--credential={CANARY}"],
    [f"credential={CANARY}"],
    [f'credential:="{CANARY}"'],
    [f"credential=@/tmp/{CANARY}"],
    [CANARY],
    [PADDED],
    ["login=loom_reader", PADDED],
    ["--credntial", CANARY],
    [f"--cred={CANARY}"],
    ["--credential"],
    # Not split into short options: argparse would refuse `-h` printing the rest.
    [f"-h{CANARY}"],
    [f"-h={CANARY}"],
    # A value given to an option that takes none: argparse's error would quote it.
    [f"--json={CANARY}"],
    [f"--help={CANARY}"],
]


@pytest.mark.parametrize("verb", ["add", "rotate"])
@pytest.mark.parametrize("given", ON_THE_COMMAND_LINE, ids=lambda g: " ".join(g))
def test_a_credential_on_the_command_line_exits_2_and_sends_nothing(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    verb: str,
    given: list[str],
) -> None:
    server = wired(_server(_row()))
    code, out, err = _live(capsys, verb, *given)
    assert code == 2
    assert "--credential-file" in err and "--credential-env" in err
    assert "nothing was sent" in err
    assert _shown_nowhere(out, err, caplog)
    assert server.bodies == {}


@pytest.mark.parametrize("verb", ["add", "rotate"])
def test_the_credential_is_read_from_stdin_a_file_or_a_variable(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    verb: str,
) -> None:
    op = ADD if verb == "add" else ROTATE
    server = wired(_server(_row(), _row(), _row()))
    _stdin(monkeypatch, f"{CANARY}\n".encode())
    assert _live(capsys, verb, "--credential-file", "-")[0] == 0
    held = tmp_path / "credential"
    held.write_bytes(f"{CANARY}\r\n".encode())
    assert _live(capsys, verb, "--credential-file", str(held))[0] == 0
    monkeypatch.setenv("LIVE_PW", CANARY)
    code, out, err = _live(capsys, verb, "--credential-env", "LIVE_PW")
    assert code == 0 and out == "ev: ready\n"
    assert [body["credential"] for body in server.sent(op)] == [CANARY] * 3
    assert _shown_nowhere(out, err, caplog)


UNREADABLE = {
    "an empty file": (["--credential-file", "{tmp}/empty"], "the credential is empty"),
    "a blank file": (["--credential-file", "{tmp}/blank"], "the credential is empty"),
    "a missing file": (["--credential-file", "{tmp}/missing"], "--credential-file: No such file"),
    "a value in place of a path": (["--credential-file", CANARY], "--credential-file: No such"),
    "an unset variable": (["--credential-env", "LIVE_PW"], "--credential-env: no variable"),
    "an empty variable": (["--credential-env", "LIVE_EMPTY"], "--credential-env: no variable"),
    "a value in place of a name": (["--credential-env", CANARY], "--credential-env: no variable"),
    "a long file": (["--credential-file", "{tmp}/long"], "longer than 65536 bytes"),
    "bytes that are not text": (["--credential-file", "{tmp}/binary"], "not UTF-8 text"),
    "both options": (
        ["--credential-file", "{tmp}/empty", "--credential-env", "LIVE_PW"],
        "not allowed with",
    ),
}


@pytest.mark.parametrize("verb", ["add", "rotate"])
@pytest.mark.parametrize("case", UNREADABLE, ids=str)
def test_an_unreadable_credential_exits_2_naming_its_option(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    verb: str,
    case: str,
) -> None:
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "blank").write_bytes(b" \n")
    (tmp_path / "long").write_bytes(CANARY.encode() * 4000)
    (tmp_path / "binary").write_bytes(CANARY.encode() + b"\xff\xfe")
    monkeypatch.setenv("LIVE_EMPTY", "")
    server = wired(_server(_row()))
    given, named = UNREADABLE[case]
    code, out, err = _live(capsys, verb, *(g.replace("{tmp}", str(tmp_path)) for g in given))
    assert code == 2
    assert named in err
    # The option's argument may be the value given in place of a path or a name.
    assert str(tmp_path) not in err and "LIVE_" not in err
    assert _shown_nowhere(out, err, caplog)
    assert server.bodies == {}


def test_rotate_without_a_credential_exits_2_naming_both_options(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(_server(_row()))
    code, _, err = _live(capsys, "rotate")
    assert code == 2
    assert cli_secrets.hint("credential") in err
    assert server.bodies == {}


def test_an_add_that_names_no_credential_sends_none_and_says_how_to_give_one(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """A re-add that keeps where the source connects keeps its credential; a first add
    is refused by the server, and the command adds the two options to its words."""
    required = {"code": "VALIDATION_ERROR", "message": "credential: required on a first add"}
    server = wired(
        _server(_row(), (422, {"detail": {**required, "reason": "credential_required"}}))
    )
    assert _live(capsys, "add", "limits:={}")[0] == 0
    code, _, err = _live(capsys, "add")
    assert code == 1
    assert "credential: required on a first add" in err
    assert cli_secrets.hint("credential") in err
    assert all("credential" not in body for body in server.sent(ADD))


@pytest.mark.parametrize(
    ("verb", "left"),
    [
        ("add", "refused; nothing was registered"),
        ("rotate", "refused; the old credential is still in use"),
    ],
)
def test_a_failed_checklist_says_what_it_left_then_each_failed_check_and_the_servers_words(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    verb: str,
    left: str,
) -> None:
    detail = {
        "code": "VALIDATION_ERROR",
        "message": "The user can write; nothing was stored.",
        "reason": "checklist",
        "checks": CHECKS,
    }
    wired(_server((422, {"detail": detail})))
    monkeypatch.setenv("LIVE_PW", CANARY)
    code, out, err = _live(capsys, verb, "--credential-env", "LIVE_PW")
    assert code == 1
    assert out.splitlines() == [
        f"ev: {left}",
        "  failed: 5: The user can write.",
        "    logs.events",
        "    run: REVOKE INSERT ON logs.* FROM loom_reader",
    ]
    assert "The user can write; nothing was stored." in err
    assert _shown_nowhere(out, err, caplog)


def test_credentialless_readd_sends_no_credential(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An add with no credential option reads no input and no variable and sends no
    credential; the server decides whether one is needed, and only its
    `credential_required` refusal adds the two options to its words."""

    class Unread(io.StringIO):
        def read(self, *_: object) -> str:
            raise AssertionError("standard input was read")

    monkeypatch.setattr("sys.stdin", Unread())
    monkeypatch.setenv("LIVE_PW", CANARY)
    moved = {"code": "VALIDATION_ERROR", "message": "send the credential again to change the host"}
    other = {"code": "VALIDATION_ERROR", "message": "limits: out of range", "reason": "limits"}
    server = wired(
        _server(
            _row(),
            (422, {"detail": {**moved, "reason": "credential_required"}}),
            (422, {"detail": other}),
        )
    )
    assert _live(capsys, "add", 'limits:={"max_execution_s": 20}')[0] == 0
    assert [
        {k: v for k, v in b.items() if k in {"name", "limits", "credential"}}
        for b in server.sent(ADD)
    ] == [{"name": "ev", "limits": {"max_execution_s": 20}}]
    code, _, err = _live(capsys, "add", "host=db2.example.com")
    assert code == 1
    assert moved["message"] in err and cli_secrets.hint("credential") in err
    code, _, err = _live(capsys, "add", 'limits:={"max_execution_s": 0}')
    assert code == 1
    assert other["message"] in err and cli_secrets.hint("credential") not in err
    assert all("credential" not in body for body in server.sent(ADD))


def test_a_leftover_argument_is_refused_unless_it_is_another_fields_token() -> None:
    """A token of the secret's field gets the credential refusal; any other argument that
    is no token of a field, a misspelt field or option included, gets the refusal that
    says it may be the credential and names where the options and fields are listed."""
    fields = ["host", "limits", "required_filters", "credential"]
    tokens = ["host=ch.example.com", "limits.max_execution_s:=20", "required_filters.a.b=ts"]
    listing = "loom call live.source.add --help --server https://loom.example.com"

    def refused(*given: str) -> str | None:
        return cli_secrets.leftover_refusal("add", ADD, given, ["credential"], fields, listing)

    assert refused(*tokens) is None
    for token in ("credential=x", "credential:=1", "credential.x=1"):
        assert refused(token) == cli_secrets.refusal("add", "credential"), token
    stray = cli_secrets.stray_refusal("add", ADD, "credential", listing)
    for token in ("x", "--x", "=x", "-c", "1a=b", PADDED, "hots=ch.example.com", "--jsn"):
        assert refused(*tokens, token) == stray, token
    assert "no field of live.source.add" in stray and f"the fields ({listing})," in stray


@pytest.mark.parametrize(
    ("verb", "given"),
    [("add", "hots=db.example.com"), ("add", "--jsn"), ("rotate", "--jsn")],
)
def test_a_misspelt_field_or_option_exits_2_saying_it_may_be_the_credential(
    wired: Wire, capsys: pytest.CaptureFixture[str], verb: str, given: str
) -> None:
    server = wired(_server(_row()))
    code, out, err = _live(capsys, verb, "--credential-env", "LIVE_PW", given)
    assert code == 2 and out == ""
    op = ADD if verb == "add" else ROTATE
    command, listing = f"loom live source {verb}", f"loom call {op} --help"
    assert err == cli_secrets.stray_refusal(command, op, "credential", listing) + "\n"
    assert given not in err
    assert server.bodies == {}


@pytest.mark.parametrize("verb", ["add", "rotate"])
def test_a_refused_leftover_lists_the_fields_at_the_server_the_run_named(
    wired: Wire, capsys: pytest.CaptureFixture[str], verb: str
) -> None:
    """`loom call <op> --help` reads the op's reference from the server the run names, so
    the line that lists the fields repeats the run's `--server` and `--profile`, and no
    `--org`, which that form of `loom call` does not send. An argument argparse itself
    refuses ends the parse with no parsed option to repeat: its refusal names the op alone."""
    server = wired(_server(_row()))
    op = ADD if verb == "add" else ROTATE
    session = ["--server", "https://loom.example.com", "--profile", "work"]
    code, out, err = _live(capsys, verb, *session, "--credential-env", "LIVE_PW", "hots=x")
    assert code == 2 and out == ""
    assert f"the fields ({shlex.join(['loom', 'call', op, '--help', *session])})," in err
    code, out, err = _live(capsys, verb, *session, f"--json={CANARY}")
    assert code == 2 and out == ""
    assert f"the fields of {op}," in err and "loom call" not in err
    assert server.bodies == {}


@pytest.mark.parametrize(
    ("given", "words"),
    [
        (["--credential-env", "LIVE_PW"], "the following arguments are required: --name"),
        (
            ["--name", "ev", "--credential-file"],
            "argument --credential-file: expected one argument",
        ),
    ],
)
def test_an_error_that_names_options_alone_keeps_argparses_words(
    wired: Wire, capsys: pytest.CaptureFixture[str], given: list[str], words: str
) -> None:
    server = wired(_server(_row()))
    with pytest.raises(SystemExit) as e:
        cli.main(["live", "source", "rotate", "--org", "acme", *given])
    assert e.value.code == 2 and words in capsys.readouterr().err
    assert server.bodies == {}


@pytest.mark.parametrize("verb", ["add", "rotate"])
def test_a_field_read_from_the_stdin_the_credential_reads_exits_2(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """`--credential-file -` reads standard input, so a `login=@-` token is refused before
    it reads it, and the credential is not left empty."""
    server = wired(_server(_row()))
    _stdin(monkeypatch, f"{CANARY}\n".encode())
    code, _, err = _live(capsys, verb, "--credential-file", "-", "login=@-")
    assert code == 2
    assert "standard input can be read once" in err
    assert server.bodies == {}


def test_the_body_sent_is_the_ops_input_and_the_call_ledger_keeps_no_credential(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's call ledger (`loom.agent_events.args`) keeps the allow-listed
    projection of the body a call sent, built through the op's input model: of the body
    these commands send, no credential in an entry or under the digest."""
    server = wired(_server(_row(), _row()))
    monkeypatch.setenv("LIVE_PW", CANARY)
    assert _live(capsys, "add", "host=ch.example.com", "--credential-env", "LIVE_PW")[0] == 0
    assert _live(capsys, "rotate", "login=loom_reader", "--credential-env", "LIVE_PW")[0] == 0
    for op, model in ((ADD, LiveSourceAddInput), (ROTATE, LiveSourceRotateInput)):
        [body] = server.sent(op)
        assert model.model_validate(body).credential == CANARY
        args = project_args(body, model)
        assert CANARY not in json.dumps(args) and "_sha256" in args
        assert body["credential"] == CANARY
        assert args == project_args({**body, "credential": "another"}, model)
