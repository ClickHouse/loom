"""A command line the server package's `loom` prints for the person to run next: one
printer in `server/cli/_client.py` builds it, with the options its run was given, and
every function of `server/cli` that holds a command's words prints through it."""

from __future__ import annotations

import argparse
import ast
import shlex
from pathlib import Path

import pytest
from loom import cli_output

import server.cli
from server.cli import _client, app, code_backfill, code_maintenance, login
from tests.unit import test_sdk_cli_declaration as sdk_pin
from tests.unit.cli_commands import session_of

GIVEN = ["--server-url", "https://staging.example", "--profile", "work", "--org", "acme"]


def server_parser() -> argparse.ArgumentParser:
    """The server package's parser, every subcommand registered."""
    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for add in app._SUBCOMMAND_BUILDERS:
        add(sub)
    return parser


def parsed(line: str) -> argparse.Namespace:
    """The arguments a run of the printed `line` parses: the line split as a POSIX shell
    splits it, less the program word. A line the parser refuses exits."""
    words = shlex.split(line)
    return server_parser().parse_args(words[words.index("loom") + 1 :])


# The functions that hold a command's words and print no option of the run, each with
# why. `<module>` is the text a module holds outside its functions. The client doctor's
# fixes are the one kind of entry a person copies.
_SENTENCE = "names a command in a sentence: what wrote a file, a refusal, where to run it"
_HELP = "a parser's help, passed by name"
_LABEL = "the label stored with a status row"
_FILE = "the text of a file `loom install` writes"
_OTHER_PROGRAM = "the words of another program's command"
_CLIENT_DOCTOR = "a fix of the client doctor, which checks the server this machine resolves"
_NO_OPTIONS = {
    "_client.<module>": _SENTENCE,
    "code_backfill._record_manual_pass": _LABEL,
    "demo._cmd_demo": _SENTENCE,
    "doctor_client.<module>": _CLIENT_DOCTOR,
    "doctor_client._agent_token_fix": _CLIENT_DOCTOR,
    "doctor_client._hook_client_line": _CLIENT_DOCTOR,
    "doctor_client.auth_check": _CLIENT_DOCTOR,
    "doctor_client.claude_code_checks": _CLIENT_DOCTOR,
    "doctor_client.codex_checks": _CLIENT_DOCTOR,
    "doctor_client.codex_limits_check": _CLIENT_DOCTOR,
    "doctor_client.token_check": _CLIENT_DOCTOR,
    "init._cmd_init": _SENTENCE,
    "init.connect_lines": _SENTENCE,
    "install._cmd_remove": _SENTENCE,
    "install._install_claude_code_mcp": _SENTENCE,
    "install._install_one": _SENTENCE,
    "install_hooks.<module>": _FILE,
    "install_hooks._load": _SENTENCE,
    "install_hooks._opencode_plugin": _FILE,
    "install_hooks._remove": _SENTENCE,
    "knowledge._record": _LABEL,
    "knowledge_source._register_exclude": _HELP,
    "login.<module>": _HELP,
    "up._claude_mcp_add_line": _OTHER_PROGRAM,
    "up.mint_token_via_container": _OTHER_PROGRAM,
}

_PRINTERS = {
    ("_client", name)
    for name in ("session_words", "session_tail", "printed_command", "typed_command")
}


def _commands() -> set[str]:
    """The first word of each command a printed line can name with an option that
    selects where it acts: the SDK's commands, the commands of this package that take
    `--server-url` or `--base-url`, and `loom code`, which takes `--org` and
    `--namespace`. `loom doctor` checks this machine."""
    named = {*login.SDK_COMMANDS, "code"}
    for words, leaf in sdk_pin._leaves(server_parser()):
        if {"--server-url", "--base-url"} & set(leaf._option_string_actions):
            named.add(words.split()[0])
    return named - {"doctor"}


def test_every_printed_command_of_the_server_package_goes_through_the_one_printer() -> None:
    """Fails when a function of `server/cli` holds the words of a command and prints
    them without the options its run was given: the command, run as printed, acts on the
    server, session or org the shell resolves.

    The rules of the SDK's pin, with its scan. The printer alone joins the words of a
    command: no module but `_client` calls `shlex.join`, and no function that takes the
    session words calls `" ".join`. A top-level function that holds a text in which
    `loom <command>` starts, or the word `loom` in a list, calls `_client.session_words`,
    `session_tail`, `printed_command` or `typed_command`, or `_NO_OPTIONS` says why not.
    Fails too when the table names a function that is gone or that the rule does not name.

    Limits, as there: which options a line carries is held by the cases of each family,
    and a command held in a method is read as its module's text."""
    trees = {
        path.stem: ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted(Path(server.cli.__file__).parent.glob("*.py"))
    }
    assert sdk_pin._shlex_joins(trees, "_client") == [], "print the command through _client"
    bare, spaced = sdk_pin._unprinted(
        trees,
        "_client",
        _PRINTERS,
        package="server.cli",
        commands=_commands(),
        reads_command=False,
        own=True,
    )
    assert sorted(spaced) == [], "join the words with _client.printed_command"
    assert sorted(bare - set(_NO_OPTIONS)) == [], "print the command through _client"
    assert sorted(set(_NO_OPTIONS) - bare) == [], "gone, or it calls the printer: remove it"


WORDS = [
    ["loom", "call", "memory.get"],
    ["loom", "knowledge", "source", "list", "--namespace", "team docs"],
    ["loom", "call", "memory.get", "memory_key=it's"],
    ["loom", "call", "memory.get", "memory_key=a\nb"],
    ["loom", "call", "memory.get", "memory_key=\x1b[31mred"],
]


@pytest.mark.parametrize("words", WORDS, ids=["plain", "space", "quote", "line feed", "escape"])
def test_the_printer_quotes_and_escapes_as_the_sdk_printer_does(words: list[str]) -> None:
    """Fails when a word that holds a space, a quote, a line feed or an escape character
    is printed other than the SDK's printer prints it, so one of the two prints a line a
    shell splits into other words or a character that drives the terminal."""
    session = ["--org", "acme"]
    after = ["--data", "@results.json"]
    assert _client.printed_command(words, session, after) == cli_output.printed_command(
        words, session, after
    )
    assert _client.printed_command(words) == cli_output.printed_command(words, ())
    assert _client.typed_command(words) == cli_output.typed_command(words, ())
    assert _client.session_tail(words) == cli_output.session_tail(words)
    # A command printed back as typed is the exact text a shell splits into its words.
    assert shlex.split(_client.typed_command([*words, *session])) == [*words, *session]


def test_an_option_value_that_begins_with_a_dash_is_one_word() -> None:
    """Fails when an option's value that begins with `-` is printed as a word of its
    own, which the parser of the printed command reads as an option."""
    for flag, value in (("--org", "-acme"), ("--org", "acme"), ("--server-url", "--x")):
        assert _client.option(flag, value) == cli_output.option(flag, value)
    args = argparse.Namespace(server_url=None, profile=None, org="-acme")
    assert _client.session_words(args) == ["--org=-acme"]


ADDRESSES = [
    "https://ci:s3cret@loom.example",
    "https://ci:s3cret@loom.example/prefix?key=s3cret#s3cret",
    "https://a:b@host:port",
    "ci:s3cret@loom.example",
    "https://loom.example/@team",
    "http://[::1]:7777",
    "https://loom.example/prefix",
    "HTTPS://Loom.Example:443/prefix?key=s3cret",
]


@pytest.mark.parametrize("address", ADDRESSES)
def test_a_printed_server_address_holds_no_credential(address: str) -> None:
    """Fails when a server address is printed with its `user:password@`, query or
    fragment, when `--server-url` is left out for a run that gave it, or when this
    printer and the SDK's show one address differently."""
    sdk = cli_output.session_words(argparse.Namespace(org=None, server=address, profile=None))
    args = argparse.Namespace(server_url=address, profile=None, org=None)
    own = _client.session_words(args, _client.SDK_OPTIONS)
    assert own == sdk and len(own) == 2
    assert _client.session_words(args) == ["--server-url", sdk[1]]
    assert "s3cret" not in " ".join(own)
    assert _client.SERVER_PLACEHOLDER == cli_output.SERVER_PLACEHOLDER
    if not set("@?#") & set(address):
        assert own[1] == address


def test_session_words_are_what_the_run_was_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a printed command names the server `connect` resolved in place of the
    one the run was given, names a server for a run that gave none, or when a table
    returns other flags or another order."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("LOOM_PROFILE", "LOOM_CONFIG_FILE", "LOOM_API_KEY_FILE", "LOOM_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_API_KEY", "t")
    monkeypatch.setenv("LOOM_BASE_URL", "https://resolved.example")

    typed = argparse.Namespace(server_url="https://staging.example/", token=None, profile=None)
    typed.org = "acme"
    assert _client.connect(typed) == ("t", "LOOM_API_KEY")
    assert typed.server_url == "https://staging.example"
    assert _client.session_words(typed) == [
        "--server-url",
        "https://staging.example/",
        "--org",
        "acme",
    ]
    # A second `connect` on the same arguments keeps the first answer.
    _client.connect(typed)
    assert _client.session_words(typed) == [
        "--server-url",
        "https://staging.example/",
        "--org",
        "acme",
    ]

    resolved = argparse.Namespace(server_url=None, token=None, profile=None, org=None)
    _client.connect(resolved)
    assert resolved.server_url == "https://resolved.example"
    assert _client.session_words(resolved) == []
    _client.connect(resolved)
    assert _client.session_words(resolved) == []

    args = server_parser().parse_args(["knowledge", "source", "list", "--namespace", "n", *GIVEN])
    assert _client.session_words(args) == GIVEN
    assert _client.session_words(args, _client.SDK_OPTIONS) == [
        "--org",
        "acme",
        "--server",
        "https://staging.example",
        "--profile",
        "work",
    ]
    assert _client.session_words(args, _client.SDK_SERVER_OPTIONS) == [
        "--server",
        "https://staging.example",
        "--profile",
        "work",
    ]
    assert _client.session_words(args, (("--org", "org"), ("--namespace", "namespace"))) == [
        "--org",
        "acme",
        "--namespace",
        "n",
    ]


def test_a_sign_in_hint_names_the_server_the_run_was_given() -> None:
    """Fails when the `loom login` a command prints after it found no token signs in to
    another server than the run was given, or carries `--org`, which selects no server."""
    none = argparse.Namespace(server_url=None, profile=None, org="acme")
    assert _client.not_signed_in(none) == "not signed in; run `loom login`"
    given = argparse.Namespace(server_url="https://staging.example", profile=None, org="acme")
    hint = _client.not_signed_in(given)
    assert hint == "not signed in; run `loom login --server https://staging.example`"
    assert session_of(hint.split("`")[1]) == (None, "https://staging.example", None)


CODE = ["--org", "acme", "--namespace", "code-x"]


@pytest.mark.parametrize(
    ("given", "tail"),
    [([], ""), (CODE, " --org acme --namespace code-x"), (CODE[2:], " --namespace code-x")],
    ids=["none", "both", "namespace"],
)
def test_a_printed_loom_code_command_names_the_org_and_namespace_given(
    given: list[str], tail: str
) -> None:
    """Fails when a `loom code` command printed by a run given `--org` or `--namespace`
    leaves it out, so the printed command indexes the deployment's default code
    namespace, or names one the run read from the settings."""
    init = server_parser().parse_args(["code", "init", *given])
    assert code_maintenance.next_line(init) == (
        f"next: loom code backfill --embed{tail}   (or --phase index, then --phase embed)"
    )
    backfill = server_parser().parse_args(["code", "backfill", *given])
    assert code_backfill.embed_line(backfill) == f"run: loom code backfill --phase embed{tail}"
    assert code_backfill.init_hint(backfill) == f"run `loom code init{tail}`"
    for line in (
        code_maintenance.next_line(init).removeprefix("next: ").split("   ")[0],
        code_backfill.embed_line(backfill).removeprefix("run: "),
        code_backfill.init_hint(backfill).split("`")[1],
    ):
        again = parsed(line)
        assert (again.org, again.namespace) == (init.org, init.namespace)
