"""The CLI loads the same dotenv file Settings reads: LOOM_ENV_FILE, else
`.env` in the working directory, never one found by searching upward from
the installed module; the shell's exports win."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from server.cli._entrypoint import _load_dotenv_like_the_container
from server.core.env_file import env_file_path

_CLI_SETTINGS = """
import json
import os
import runpy
import sys

entrypoint = sys.argv[1]
sys.argv = ["loom", "--version"]
assert "server.settings" not in sys.modules
try:
    if entrypoint == "module":
        runpy.run_module("server.cli", run_name="__main__")
    else:
        from server.cli import main
        raise SystemExit(main())
except SystemExit as exc:
    assert exc.code in (None, 0), exc.code

assert "server.settings" in sys.modules
from server.settings import settings
print(json.dumps({
    "provider": settings.llm_provider,
    "resolver": settings.memory_conflict_resolver_enabled,
    "openai_key": os.environ.get("OPENAI_API_KEY"),
    "anthropic_key": os.environ.get("ANTHROPIC_API_KEY"),
}))
"""


def _cli_settings(
    tmp_path: Path,
    entrypoint: str,
    selection: str,
    contents: str,
    exports: dict[str, str],
) -> dict[str, object]:
    (tmp_path / ".env").write_text(contents)
    selected = tmp_path / "keys.env"
    selected.write_text(contents)
    root = Path(__file__).resolve().parents[2]
    env = {
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PATH": os.defpath,
        "PYTHONPATH": os.pathsep.join([str(root), str(root / "sdk/python")]),
        **exports,
    }
    if selection != "default":
        env["LOOM_ENV_FILE"] = {
            "selected": str(selected),
            "tilde": "~/keys.env",
            "disabled": "",
        }[selection]
    result = subprocess.run(
        [sys.executable, "-B", "-c", _CLI_SETTINGS, entrypoint],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("entrypoint", ["console", "module"])
@pytest.mark.parametrize("selection", ["selected", "default", "tilde"])
@pytest.mark.parametrize(
    "provider,key", [("openai", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY")]
)
def test_cli_initializes_singleton_from_key_only_env_file(
    tmp_path: Path, entrypoint: str, selection: str, provider: str, key: str
) -> None:
    actual = _cli_settings(tmp_path, entrypoint, selection, f"{key}=file-key\n", {})
    assert actual == {
        "provider": provider,
        "resolver": True,
        "openai_key": "file-key" if provider == "openai" else None,
        "anthropic_key": "file-key" if provider == "anthropic" else None,
    }


@pytest.mark.parametrize("entrypoint", ["console", "module"])
@pytest.mark.parametrize(
    "settings_lines,exports,selection,provider,resolver,key",
    [
        pytest.param(
            "LOOM_LLM_PROVIDER=openai\n",
            {},
            "selected",
            "openai",
            True,
            "file-key",
            id="explicit-openai",
        ),
        pytest.param(
            "LOOM_LLM_PROVIDER=fake\n",
            {},
            "selected",
            "fake",
            False,
            "file-key",
            id="explicit-fake",
        ),
        pytest.param(
            "LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=false\n",
            {},
            "selected",
            "openai",
            False,
            "file-key",
            id="explicit-resolver-off",
        ),
        pytest.param(
            "LOOM_LLM_PROVIDER=fake\nLOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=true\n",
            {},
            "selected",
            "fake",
            True,
            "file-key",
            id="explicit-resolver-on",
        ),
        pytest.param(
            "",
            {"OPENAI_API_KEY": "shell-key"},
            "selected",
            "openai",
            True,
            "shell-key",
            id="exported-key-wins",
        ),
        pytest.param(
            "",
            {"OPENAI_API_KEY": ""},
            "selected",
            "fake",
            False,
            "",
            id="empty-export-wins",
        ),
        pytest.param(
            "LOOM_LLM_PROVIDER=openai\n",
            {"LOOM_LLM_PROVIDER": "fake"},
            "selected",
            "fake",
            False,
            "file-key",
            id="exported-provider-wins",
        ),
        pytest.param("", {}, "disabled", "fake", False, None, id="file-loading-disabled"),
        pytest.param(
            "",
            {"OPENAI_API_KEY": "shell-key"},
            "disabled",
            "openai",
            True,
            "shell-key",
            id="export-with-file-loading-disabled",
        ),
    ],
)
def test_cli_preserves_explicit_settings_and_environment_precedence(
    tmp_path: Path,
    entrypoint: str,
    settings_lines: str,
    exports: dict[str, str],
    selection: str,
    provider: str,
    resolver: bool,
    key: str | None,
) -> None:
    contents = "OPENAI_API_KEY=file-key\n" + settings_lines
    actual = _cli_settings(tmp_path, entrypoint, selection, contents, exports)
    assert actual == {
        "provider": provider,
        "resolver": resolver,
        "openai_key": key,
        "anthropic_key": None,
    }


@pytest.fixture
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    # The loader writes os.environ itself. setenv first, so monkeypatch records
    # each name's state before the test and restores it after, whatever the
    # loader added (delenv of an absent name records nothing).
    for k in ("LOOM_ENV_FILE", "ZZ_DOTENV_A", "ZZ_DOTENV_B"):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k)
    return tmp_path


def test_reads_the_working_directory_env_without_overriding_exports(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    (cwd / ".env").write_text("ZZ_DOTENV_A=file\nZZ_DOTENV_B=file\n")
    monkeypatch.setenv("ZZ_DOTENV_B", "shell")
    _load_dotenv_like_the_container(env_file_path())
    assert os.environ["ZZ_DOTENV_A"] == "file" and os.environ["ZZ_DOTENV_B"] == "shell"


def test_loom_env_file_names_the_file_and_empty_reads_none(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    (cwd / ".env").write_text("ZZ_DOTENV_A=cwd\n")
    (cwd / "other.env").write_text("ZZ_DOTENV_A=other\n")
    monkeypatch.setenv("LOOM_ENV_FILE", "")
    _load_dotenv_like_the_container(env_file_path())
    assert "ZZ_DOTENV_A" not in os.environ
    monkeypatch.setenv("LOOM_ENV_FILE", str(cwd / "other.env"))
    _load_dotenv_like_the_container(env_file_path())
    assert os.environ["ZZ_DOTENV_A"] == "other"


def test_no_env_in_the_working_directory_reads_nothing(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    (cwd / "sub").mkdir()
    (cwd / ".env").write_text("ZZ_DOTENV_A=parent\n")
    monkeypatch.chdir(cwd / "sub")
    _load_dotenv_like_the_container(env_file_path())
    assert "ZZ_DOTENV_A" not in os.environ


def test_an_export_in_another_letter_case_wins_over_the_file(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings matches a LOOM_* name in any letter case, so a lower-case export holds it:
    fails when the file's line is copied beside the export, where the file's would win."""
    for k in ("LOOM_ZZ_DOTENV", "loom_zz_dotenv"):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k)
    (cwd / ".env").write_text("LOOM_ZZ_DOTENV=file\nZZ_DOTENV_A=file\n")
    monkeypatch.setenv("loom_zz_dotenv", "shell")
    _load_dotenv_like_the_container(env_file_path())
    held = [v for k, v in os.environ.items() if k.upper() == "LOOM_ZZ_DOTENV"]
    assert held == ["shell"] and os.environ["ZZ_DOTENV_A"] == "file"


def test_python_dotenv_disabled_copies_nothing(cwd: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI's load copies nothing while PYTHON_DOTENV_DISABLED is true, as `load_dotenv`
    loads nothing: fails when the load ignores the flag. Each value:
    `test_python_dotenv_disabled_reads_as_load_dotenv_reads_it`."""
    (cwd / ".env").write_text("ZZ_DOTENV_A=file\n")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    _load_dotenv_like_the_container(env_file_path())
    assert "ZZ_DOTENV_A" not in os.environ


@pytest.mark.parametrize(
    ("content", "error"),
    [
        (b"ZZ_DOTENV_A=\xff\xfe\n", UnicodeDecodeError),
        (b"ZZ_DOTENV_A=a\x00b\n", ValueError),
        (None, PermissionError),
    ],
    ids=["undecodable", "nul-byte", "unreadable"],
)
def test_a_file_the_copy_cannot_apply_stops_the_command_naming_it(
    cwd: Path, capsys: pytest.CaptureFixture[str], content: bytes | None, error: type[Exception]
) -> None:
    """An undecodable file, a value os.environ refuses and a file the process may not read
    raise from the load, and the command stops with exit code 2 and a line naming the
    file: fails when the load swallows one, which runs the command with part of the file
    (a NUL byte) or leaves the settings load to end it with a traceback (the other two),
    or when the command runs on."""
    from server.cli import _entrypoint

    env = cwd / ".env"
    env.write_bytes(content or b"ZZ_DOTENV_A=file\n")
    if content is None:
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("a mode bit stops no read here")
        env.chmod(0)
    with pytest.raises(error):
        _load_dotenv_like_the_container(env_file_path())
    assert _entrypoint.main(["--version"]) == 2
    assert capsys.readouterr().err.startswith("✗ cannot load .env: ")


def test_the_stop_names_the_file_read_though_its_copy_named_another(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file whose LOOM_ENV_FILE line comes before a value the environment refuses: the
    copy sets LOOM_ENV_FILE before it stops, and the line still names the file read.
    Fails when the line reads the path again after the copy."""
    from server.cli import _entrypoint

    (cwd / ".env").write_bytes(b"LOOM_ENV_FILE=other.env\nZZ_DOTENV_A=a\x00b\n")
    assert _entrypoint.main(["--version"]) == 2
    assert capsys.readouterr().err.startswith("✗ cannot load .env: ")


def test_the_verify_chain_route_stops_on_a_file_it_cannot_load(
    cwd: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`loom compliance verify-chain` reads the server's ClickHouse, so it is no SDK
    command: it loads the file through the same step as every server command and stops
    with exit code 2 and the line naming it, rather than read the chain without its keys.
    Fails when the entry point leaves it to the SDK's path or reads the chain anyway."""
    from server.cli import _entrypoint, compliance_chain

    def read_chain(_argv: list[str]) -> int:
        raise AssertionError("the chain was read")

    monkeypatch.setattr(compliance_chain, "main", read_chain)
    (cwd / ".env").write_bytes(b"ZZ_DOTENV_A=a\x00b\n")
    assert _entrypoint.main(["compliance", "verify-chain"]) == 2
    assert capsys.readouterr().err.startswith("✗ cannot load .env: ")


_CLIENT_ONLY = """
import json
import os
import sys

from server.cli import main

try:
    code = main(sys.argv[1:])
except SystemExit as exc:
    code = exc.code
from server.settings import settings

print(json.dumps({
    "code": code,
    "env_file": os.environ.get("LOOM_ENV_FILE"),
    "settings_file": os.environ.get("LOOM_SETTINGS_FILE"),
    "read": sorted(settings.loaded_from("env_file") | settings.loaded_from("settings_file")),
}))
"""


@pytest.mark.parametrize("argv", [["lite", "--help"], ["whoami", "--help"]], ids=["lite", "sdk"])
@pytest.mark.parametrize("selection", ["default", "selected", "settings-file"])
def test_a_command_that_reads_no_settings_files_runs_beside_ones_that_do_not_decode(
    tmp_path: Path, argv: list[str], selection: str
) -> None:
    """Lite reads its data directory's file and an SDK command its session, so the
    process-wide settings of either read no dotenv or settings file: not the working
    directory's `.env`, here undecodable, nor the one LOOM_ENV_FILE names, nor the YAML
    file LOOM_SETTINGS_FILE names, here undecodable too, and both variables are in the
    environment as before when the command runs. Fails when importing the CLI reads a
    file, which ends the command in a traceback or loads LOOM_ENV_FILE's values, or when
    either variable is left changed."""
    (tmp_path / ".env").write_bytes(b"LOOM_LLM_PROVIDER=\xff\xfe\n")
    selected = tmp_path / "keys.env"
    selected.write_text("LOOM_LLM_PROVIDER=openai\n")
    yaml_file = tmp_path / "loom.yaml"
    yaml_file.write_bytes("version: 1\nsettings: {}\n".encode("utf-16"))
    root = Path(__file__).resolve().parents[2]
    env = {
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PATH": os.defpath,
        "PYTHONPATH": os.pathsep.join([str(root), str(root / "sdk/python")]),
    }
    if selection == "selected":
        env["LOOM_ENV_FILE"] = str(selected)
    if selection == "settings-file":
        env["LOOM_SETTINGS_FILE"] = str(yaml_file)
    result = subprocess.run(
        [sys.executable, "-B", "-c", _CLIENT_ONLY, *argv],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[-1]) == {
        "code": 0,
        "env_file": env.get("LOOM_ENV_FILE"),
        "settings_file": env.get("LOOM_SETTINGS_FILE"),
        "read": [],
    }


def test_a_python_dotenv_whose_reader_moved_raises(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A python-dotenv whose reader moved raises from the load and the command, rather
    than leave every provider key unset: fails when either swallows it."""
    from server.cli import _entrypoint

    def moved(_: str) -> dict[str, str]:
        raise ImportError("cannot import name 'DotEnv' from 'dotenv.main'")

    (cwd / ".env").write_text("ZZ_DOTENV_A=file\n")
    monkeypatch.setattr(_entrypoint, "dotenv_copies", moved)
    with pytest.raises(ImportError):
        _load_dotenv_like_the_container(env_file_path())
    with pytest.raises(ImportError):
        _entrypoint.main(["--version"])


@pytest.mark.parametrize("flag", ["1", "TRUE", "t", "Yes", "y", "0", "false", "no", "on", ""])
def test_python_dotenv_disabled_reads_as_load_dotenv_reads_it(
    cwd: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """The copy takes each PYTHON_DOTENV_DISABLED value as python-dotenv's `load_dotenv`
    does, a false one copying the file's line: fails when the two part on any value."""
    from dotenv import load_dotenv

    from server.core.env_file import dotenv_copies

    (cwd / ".env").write_text("ZZ_DOTENV_A=file\n")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", flag)
    copied = "ZZ_DOTENV_A" in dotenv_copies(str(cwd / ".env"))
    load_dotenv(cwd / ".env", override=False)
    assert copied == ("ZZ_DOTENV_A" in os.environ)
    assert copied == (flag.casefold() not in {"1", "true", "t", "yes", "y"})


def test_a_value_the_file_fills_from_another_takes_the_environments_first(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`${VAR}` in the file is filled from the environment ahead of the file's own line, as
    `load_dotenv` without override fills it: fails when the file's line wins."""
    (cwd / ".env").write_text("ZZ_DOTENV_A=file\nZZ_DOTENV_B=${ZZ_DOTENV_A}\n")
    monkeypatch.setenv("ZZ_DOTENV_A", "shell")
    _load_dotenv_like_the_container(env_file_path())
    assert os.environ["ZZ_DOTENV_B"] == "shell"


def test_a_name_the_file_repeats_in_another_case_keeps_its_first_spelling_on_windows(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the environment reads a name in any letter case, `load_dotenv` sets its first
    spelling and skips a later one: fails when the copy takes a later spelling."""
    from server.core import env_file

    for k in ("ZZ_DOTENV_A", "ZZ_DOTENV_B", "ZZ_DOTENV_C"):
        monkeypatch.delenv(k, raising=False)
        monkeypatch.delenv(k.lower(), raising=False)
    (cwd / ".env").write_text(
        "ZZ_DOTENV_A=file\nzz_dotenv_a=\nZZ_DOTENV_B=b\n"
        # A bare name sets nothing, so the later spelling is the first one set.
        "ZZ_DOTENV_C\nzz_dotenv_c=c\n"
    )
    monkeypatch.setattr(env_file, "_CASE_BLIND", True)
    assert env_file.dotenv_copies(str(cwd / ".env")) == {
        "ZZ_DOTENV_A": "file",
        "ZZ_DOTENV_B": "b",
        "zz_dotenv_c": "c",
    }
    monkeypatch.setattr(env_file, "_CASE_BLIND", False)
    assert env_file.dotenv_copies(str(cwd / ".env"))["zz_dotenv_a"] == ""


def test_every_spelling_of_a_loom_name_is_copied_on_windows(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Settings` reads every spelling of a LOOM_* name in the file, the last one set
    winning, so the copy keeps them all where the environment ignores letter case: fails
    when it drops one."""
    from server.core import env_file

    for k in ("LOOM_ZZ_DOTENV", "loom_zz_dotenv"):
        monkeypatch.delenv(k, raising=False)
    (cwd / ".env").write_text("LOOM_ZZ_DOTENV=first\nloom_zz_dotenv=last\n")
    monkeypatch.setattr(env_file, "_CASE_BLIND", True)
    assert env_file.dotenv_copies(str(cwd / ".env")) == {
        "LOOM_ZZ_DOTENV": "first",
        "loom_zz_dotenv": "last",
    }
