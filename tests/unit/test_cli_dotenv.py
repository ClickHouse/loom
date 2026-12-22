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
    _load_dotenv_like_the_container()
    assert os.environ["ZZ_DOTENV_A"] == "file" and os.environ["ZZ_DOTENV_B"] == "shell"


def test_loom_env_file_names_the_file_and_empty_reads_none(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    (cwd / ".env").write_text("ZZ_DOTENV_A=cwd\n")
    (cwd / "other.env").write_text("ZZ_DOTENV_A=other\n")
    monkeypatch.setenv("LOOM_ENV_FILE", "")
    _load_dotenv_like_the_container()
    assert "ZZ_DOTENV_A" not in os.environ
    monkeypatch.setenv("LOOM_ENV_FILE", str(cwd / "other.env"))
    _load_dotenv_like_the_container()
    assert os.environ["ZZ_DOTENV_A"] == "other"


def test_no_env_in_the_working_directory_reads_nothing(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    (cwd / "sub").mkdir()
    (cwd / ".env").write_text("ZZ_DOTENV_A=parent\n")
    monkeypatch.chdir(cwd / "sub")
    _load_dotenv_like_the_container()
    assert "ZZ_DOTENV_A" not in os.environ


def test_an_export_in_another_letter_case_wins_over_the_file(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings matches a LOOM_* name in any letter case, so a lower-case export holds it:
    fails when the file's line is copied beside the export, where the file's would win."""
    import os

    for k in ("LOOM_ZZ_DOTENV", "loom_zz_dotenv"):
        monkeypatch.setenv(k, "")
        monkeypatch.delenv(k)
    (cwd / ".env").write_text("LOOM_ZZ_DOTENV=file\nZZ_DOTENV_A=file\n")
    monkeypatch.setenv("loom_zz_dotenv", "shell")
    _load_dotenv_like_the_container()
    held = [v for k, v in os.environ.items() if k.upper() == "LOOM_ZZ_DOTENV"]
    assert held == ["shell"] and os.environ["ZZ_DOTENV_A"] == "file"


@pytest.mark.parametrize("flag", ["1", "True", "t", "yes", "Y"])
def test_python_dotenv_disabled_copies_nothing(
    cwd: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """The copy reads the file as python-dotenv's `load_dotenv` does, which loads nothing
    while PYTHON_DOTENV_DISABLED is true: fails when the copy ignores the flag."""
    import os

    (cwd / ".env").write_text("ZZ_DOTENV_A=file\n")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", flag)
    _load_dotenv_like_the_container()
    assert "ZZ_DOTENV_A" not in os.environ


def test_a_value_the_file_fills_from_another_takes_the_environments_first(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`${VAR}` in the file is filled from the environment ahead of the file's own line, as
    `load_dotenv` without override fills it: fails when the file's line wins."""
    import os

    (cwd / ".env").write_text("ZZ_DOTENV_A=file\nZZ_DOTENV_B=${ZZ_DOTENV_A}\n")
    monkeypatch.setenv("ZZ_DOTENV_A", "shell")
    _load_dotenv_like_the_container()
    assert os.environ["ZZ_DOTENV_B"] == "shell"


def test_a_name_the_file_repeats_in_another_case_keeps_its_first_spelling_on_windows_and_a_loom_name_every_one(
    cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the environment reads a name in any letter case, `load_dotenv` sets its first
    spelling and skips a later one, and a LOOM_* name keeps every spelling, as `Settings`
    reads the file: fails when the copy takes a later spelling of another name, or drops
    one of a LOOM_* name."""
    from server.core import env_file

    names = ("ZZ_DOTENV_A", "ZZ_DOTENV_B", "ZZ_DOTENV_C", "LOOM_ZZ_DOTENV")
    for k in names:
        monkeypatch.delenv(k, raising=False)
        monkeypatch.delenv(k.lower(), raising=False)
    (cwd / ".env").write_text(
        "ZZ_DOTENV_A=file\nzz_dotenv_a=\nZZ_DOTENV_B=b\n"
        # A bare name sets nothing, so the later spelling is the first one set.
        "ZZ_DOTENV_C\nzz_dotenv_c=c\n"
        # Every spelling of a LOOM_* name goes in: the last one set wins, as in `Settings`.
        "LOOM_ZZ_DOTENV=first\nloom_zz_dotenv=last\n"
    )
    monkeypatch.setattr(env_file, "_CASE_BLIND", True)
    copies = env_file.dotenv_copies(str(cwd / ".env"))
    assert copies == {
        "ZZ_DOTENV_A": "file",
        "ZZ_DOTENV_B": "b",
        "zz_dotenv_c": "c",
        "LOOM_ZZ_DOTENV": "first",
        "loom_zz_dotenv": "last",
    }
    monkeypatch.setattr(env_file, "_CASE_BLIND", False)
    assert env_file.dotenv_copies(str(cwd / ".env"))["zz_dotenv_a"] == ""
