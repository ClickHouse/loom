"""What `loom install` (`server.cli.install`) and its code hook half
(`server.cli.install_hooks`) both use: where each client keeps its MCP config, the
record-sessions question, ~/.loom/config.json, and the JSON-with-comments check.
`install` imports `install_hooks`, and both import this module, so `install_hooks`
never imports `install`.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from server.cli._client import config_file, server_shown
from server.cli._paths import write_private
from server.cli.install_diff import InstallPreview
from server.code.domain.clients import HOOK_CLIENTS
from server.identity.app.token_clients import CONFIG_PATHS

# Claude Code keeps its MCP servers in ~/.claude.json through `claude mcp add`
# (_install_claude_code_mcp), so for it the path is only a probe: ~/.claude exists once
# it has run.
_CLAUDE_CODE_PROBE = {
    "darwin": "~/.claude/settings.json",
    "linux": "~/.claude/settings.json",
    "win32": "%USERPROFILE%\\.claude\\settings.json",
}
# Kiro's IDE and CLI read one user-level file; its entry is the default `mcpServers`
# shape (`url` + `headers`). The token mint's table has no row for it.
_KIRO_CONFIG = {
    "darwin": "~/.kiro/settings/mcp.json",
    "linux": "~/.kiro/settings/mcp.json",
    "win32": "%USERPROFILE%\\.kiro\\settings\\mcp.json",
}
# GitHub Copilot CLI's user MCP file; $COPILOT_HOME moves the whole directory
# (resolve_install_path). The token mint's table has no row for it either.
_COPILOT_CONFIG = {
    "darwin": "~/.copilot/mcp-config.json",
    "linux": "~/.copilot/mcp-config.json",
    "win32": "%USERPROFILE%\\.copilot\\mcp-config.json",
}
# Per-client config file: the token mint's table, so its `clients` and `loom install`
# name the same files, plus the `kiro` and `copilot` rows, which only `loom install` has.
INSTALL_CLIENTS: dict[str, dict[str, str]] = {
    **CONFIG_PATHS,
    "claude-code": _CLAUDE_CODE_PROBE,
    "kiro": _KIRO_CONFIG,
    "copilot": _COPILOT_CONFIG,
}

_RECORD_SESSIONS_SCOPE = (
    "Applies only to a namespace that is yours alone; a shared namespace's recording is its "
    "admin's switch. Turn it off any time on the Conversations page, or ask your agent to "
    "stop recording."
)
# The one install question, `record_sessions`: the Claude Code plugin's option shows the
# same words (`test_cli_install.py` holds them equal).
RECORD_SESSIONS_COPY = (
    "Off: Loom still keeps the prompts and replies it learns memories from (secrets removed, "
    "no tool output), and you and your agent can search them by words. On: Loom also keeps "
    "every turn as it happens, with titles, on the Conversations page, searchable by meaning. "
    + _RECORD_SESSIONS_SCOPE
)
# The same question for Cursor, whose plugin has no capture hooks: off, Loom keeps nothing of
# its conversations.
CURSOR_RECORD_SESSIONS_COPY = (
    "Off: Loom keeps nothing of Cursor's conversations. On: Loom keeps each conversation's "
    "turns when its session ends, with titles, on the Conversations page, searchable by "
    "meaning. " + _RECORD_SESSIONS_SCOPE
)
# The capture `loom install` sets up itself, in the order a run reaches it, with the copy of
# its record-sessions question.
_CAPTURE_COPY = {"codex": RECORD_SESSIONS_COPY, "cursor": CURSOR_RECORD_SESSIONS_COPY}


def codex_config_path() -> Path:
    """The config.toml `codex mcp add` writes: under $CODEX_HOME, else ~/.codex."""
    return Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().absolute() / "config.toml"


def claude_settings_path() -> Path:
    """Claude Code's settings.json, following CLAUDE_CONFIG_DIR."""
    from server.cli.doctor_client import claude_dir

    return claude_dir(Path.home(), os.environ).expanduser().absolute() / "settings.json"


def claude_config_path() -> Path:
    """Claude Code's user MCP config (`claude mcp add -s user` writes this)."""
    from server.cli.doctor_client import _claude_config_file

    return _claude_config_file(Path.home(), os.environ, ".claude.json")[0].expanduser().absolute()


def loom_config_path() -> Path:
    return config_file().expanduser().absolute()


def object_section(document: dict[str, Any], key: str, path: Path) -> dict[str, Any]:
    """Missing sections can be created; existing non-objects belong to the user."""
    value = document.get(key, {})
    if not isinstance(value, dict):
        raise ValueError(f"{path}: {key} is not an object; the file was not changed")
    return value


def install_cli_environment(client: str) -> dict[str, str]:
    """Give external clients the same absolute profile used by the file writer."""
    env = dict(os.environ)
    if client == "codex":
        env["CODEX_HOME"] = str(codex_config_path().parent)
    elif env.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = str(claude_config_path().parent)
    return env


def resolve_install_path(client: str) -> Path:
    """Map (client, current OS) → expanded config file path."""
    if client == "opencode":
        return _opencode_config_path()
    if client == "codex":
        return codex_config_path()
    if client == "claude-code":
        return claude_settings_path()
    if client == "copilot" and os.environ.get("COPILOT_HOME"):
        return Path(os.environ["COPILOT_HOME"]).expanduser().absolute() / "mcp-config.json"
    spec = INSTALL_CLIENTS[client]
    osname = sys.platform
    # Unknown platforms fall back to the linux convention.
    key = "darwin" if osname == "darwin" else "win32" if osname == "win32" else "linux"
    raw = spec[key]
    # Expand both ~ (home) and %ENV% (Windows) forms regardless of host OS.
    raw = os.path.expanduser(raw)
    raw = os.path.expandvars(raw)
    return Path(raw).absolute()


# The files OpenCode's `mcp add --global` looks for in its config directory, in its
# order; with none there it creates the first.
_OPENCODE_CONFIG_NAMES = (
    "opencode.json",
    "opencode.jsonc",
    os.path.join(".opencode", "opencode.json"),
    os.path.join(".opencode", "opencode.jsonc"),
)


def opencode_config_dir() -> Path:
    """OpenCode's global config directory: $OPENCODE_CONFIG_DIR, else
    $XDG_CONFIG_HOME/opencode, else ~/.config/opencode (Windows too)."""
    return (
        Path(
            os.environ.get("OPENCODE_CONFIG_DIR")
            or os.path.join(
                os.environ.get("XDG_CONFIG_HOME")
                or os.path.join(os.path.expanduser("~"), ".config"),
                "opencode",
            )
        )
        .expanduser()
        .absolute()
    )


def _opencode_config_path() -> Path:
    """OpenCode's global config file: the first of `_OPENCODE_CONFIG_NAMES` in its config
    directory that exists, or opencode.json when none does."""
    directory = opencode_config_dir()
    for name in _OPENCODE_CONFIG_NAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return directory / _OPENCODE_CONFIG_NAMES[0]


class RecordSessions:
    """One `loom install` run's `record_sessions` answer for the capture it sets up itself:
    Codex's, which has no plugin options, and Cursor's, which has no plugin hooks. The flag
    answers it; else the first of `clients` with no stored answer asks on a terminal, once a
    run. That answer is also every later client's, so the question shows each one's copy."""

    def __init__(
        self,
        flag: bool | None,
        clients: Sequence[str],
        *,
        allow_prompt: bool = True,
        answers: dict[str, bool] | None = None,
    ) -> None:
        self.flag = flag
        self.clients = [c for c in _CAPTURE_COPY if c in clients]
        self.allow_prompt = allow_prompt
        self.answers = answers or {}

    def answer(self, client: str, stored: object = None, *, dry_run: bool) -> bool | None:
        """`client`'s answer; None (nothing written) with no flag and no terminal, or when
        `client` has an answer stored (`stored`), which a re-run to refresh the token keeps
        without asking."""
        if self.flag is not None:
            return self.flag
        if client in self.answers:
            return self.answers[client]
        if isinstance(stored, bool) or dry_run or not self.allow_prompt or not sys.stdin.isatty():
            return None
        applies = self.clients[self.clients.index(client) :]
        copy = _CAPTURE_COPY[client]
        if len(applies) > 1:
            labels = {c: HOOK_CLIENTS[c].label for c in applies}
            copy = f"The answer applies to {' and '.join(labels.values())}.\n" + "\n".join(
                f"{labels[c]}: {_CAPTURE_COPY[c]}" for c in applies
            )
        print(f"\nKeep full session transcripts (record_sessions, off by default)\n{copy}")
        try:
            reply = input("Keep full session transcripts? [y/N] ")
        except EOFError:
            return None
        self.flag = reply.strip().lower() in {"y", "yes"}
        return self.flag


def print_dry_run(path: Path, changes: dict[str, Any]) -> None:
    """The preview of a config write: the keys this command sets, the token
    shown as `<token>`, never the whole merged file — it holds this token and
    whatever other credentials the file already carries (other servers'
    headers, provider keys in an `env` block), and this lands in terminals and
    logs."""
    print(f"would write to: {path}")
    print(json.dumps(changes, indent=2))
    print("  (every other key in the file is kept as it is)")


def write_loom_config(
    server_url: str | None = None,
    token: str | None = None,
    *,
    label: str,
    dry_run: bool,
    record_sessions: RecordSessions | None = None,
    preview: InstallPreview | None = None,
    shunt_max_lines: int | None = None,
    shunt_read_cap: int | None = None,
) -> bool:
    """Merge the supplied settings into the active Loom config, the file both coding-agent
    plugins and the code hook read when LOOM_BASE_URL / LOOM_API_KEY are not exported (0600,
    merging what exists), and Codex's `record_sessions` answer when `record_sessions` gives
    one. The file is written, and the line printed, only when its bytes change; a file that
    already holds them is made owner-only when it is not. False, with an `ERROR (<label>)`
    line, when the file cannot be read as a JSON object."""
    path = loom_config_path()
    existing: dict[str, Any] = {}
    try:
        if preview is not None:
            before = preview.read(path)
            existed = before is not None
            before = before or ""
        else:
            existed = path.exists()
            before = path.read_text(encoding="utf-8") if existed else ""
        if existed:
            existing = json.loads(before)
    except (OSError, ValueError) as e:  # ValueError: not UTF-8, or not JSON
        print(
            f"ERROR ({label}): could not read {path} as JSON ({e}); nothing was written there.",
            file=sys.stderr,
        )
        return False
    if existed and not isinstance(existing, dict):
        print(
            f"ERROR ({label}): {path} top level is not a JSON object; nothing was written there.",
            file=sys.stderr,
        )
        return False
    # Thresholds also apply to hooks installed for a different client or server.
    changes: dict[str, Any] = {}
    if server_url is not None:
        existing["url"] = server_url.rstrip("/")
        changes["url"] = server_shown(existing["url"])
    if token is not None:
        existing["token"] = token
        changes["token"] = "<token>"
    answer = (
        record_sessions.answer("codex", existing.get("record_sessions"), dry_run=dry_run)
        if record_sessions
        else None
    )
    if answer is not None:
        existing["record_sessions"] = changes["record_sessions"] = answer
    # The code hook reads these when the environment does not name them. A run that
    # omits the flags leaves a value the file already holds.
    if shunt_max_lines is not None:
        existing["shunt_max_lines"] = changes["shunt_max_lines"] = shunt_max_lines
    if shunt_read_cap is not None:
        existing["shunt_read_cap"] = changes["shunt_read_cap"] = shunt_read_cap
    rendered = json.dumps(existing, indent=2) + "\n"
    if preview is not None:
        preview.add(path, before if existed else None, rendered, label=label)
    if dry_run:
        print_dry_run(path, changes)
    elif rendered != before:
        write_private(path, rendered)
        print(f"✓ {label}: wrote {' + '.join(changes)} → {path} (0600)")
    elif sys.platform != "win32" and path.stat().st_mode & 0o077:
        # Windows reports the owner's bits as group and other too, and chmod there sets
        # only the read-only flag.
        os.chmod(path, 0o600)
        print(f"✓ {label}: made {path} owner-only (0600)")
    return True


def has_json_comments(text: str) -> bool:
    """True when `text` holds a `//` or `/* */` comment outside a string: JSON with
    comments, which some clients (Gemini CLI) read and `json` refuses."""
    in_string = escaped = False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "/" and text[i + 1 : i + 2] in ("/", "*"):
            return True
    return False
