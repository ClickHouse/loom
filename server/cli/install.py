"""`loom install`: wire Loom into a local AI client's config (Claude Desktop,
Cursor, VS Code, Claude Code, Codex), plus the capture hooks, and the code hook of the
clients whose hook does not ship with a plugin (`server.cli.install_hooks`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from server.cli import install_hooks
from server.cli._client import (
    DEFAULT_BASE_URL,
    TOKEN_PLACEHOLDER,
    agent_mode,
    default_base_url,
    found_token,
    option,
    placeholder_left,
    post_op,
    resolve_server_url,
    resolve_token,
    server_shown,
    server_stored,
)
from server.cli._install_common import (
    INSTALL_CLIENTS,
    RecordSessions,
    claude_config_path,
    claude_settings_path,
    codex_config_path,
    has_json_comments,
    install_cli_environment,
    loom_config_path,
    object_section,
    print_dry_run,
    resolve_install_path,
    write_loom_config,
)
from server.cli._paths import check_write, deleted_path, observed_write, write_private
from server.cli.install_diff import InstallPreview, redact_text
from server.cli.install_lock import InstallLockError, install_lock
from server.cli.jsonc_edit import JsoncEditError, load_object, remove_nested_key, upsert_nested_key
from server.code.domain.clients import HOOK_CLIENTS, HOOK_INSTALL_CLIENTS
from server.code.domain.units import LARGE_REPLY_TOOLS
from server.identity.app.token_clients import (
    CODEX_TOKEN_ENV,
    CODING_CLIENTS,
    CODING_TOOLSET,
    COMPACT_SCHEMA_PROFILE,
    codex_config_toml,
    codex_tool_tables,
    config_key,
    config_path_keys,
    mcp_entry,
)

# ============================================================
# `loom install` — wire Loom into a local AI client's config
# ============================================================

# The coding agents, which mount the `coding` toolset: the token mint's, and Copilot CLI.
_CODING_INSTALL_CLIENTS = CODING_CLIENTS | {"copilot"}


def _detect_installed_clients() -> list[str]:
    """Best-effort detection: a client counts as present if its config
    directory exists. Lets `loom install` (no --client) wire every editor the
    user actually has, in one pass, instead of one-at-a-time. Conservative — a
    missing dir just means "skip", never an error."""
    found: list[str] = []
    for client in INSTALL_CLIENTS:
        try:
            if client == "gemini":
                # Google Antigravity also creates ~/.gemini/, so the directory alone does
                # not mean Gemini CLI is installed: ask for its settings file or its binary.
                if resolve_install_path(client).exists() or shutil.which("gemini"):
                    found.append(client)
            elif resolve_install_path(client).parent.exists():
                found.append(client)
        except Exception:  # noqa: BLE001 — detection must never crash install
            continue
    return found


# `?schema_profile=` values a client URL may name. `plugin` is the Claude Code and
# Codex plugin endpoint, not the default for an MCP entry.
_SCHEMA_PROFILES = ("compact", "standard", "full", "plugin")


def _schema_profile_arg(value: str) -> str:
    """`--schema-profile`: a listing profile, or '' for the client's default."""
    v = value.strip().lower()
    if v == "" or v in _SCHEMA_PROFILES:
        return v
    raise argparse.ArgumentTypeError(
        f"{value!r} is not a schema profile: one of {', '.join(_SCHEMA_PROFILES)}"
    )


def _bounded_int(value: str, *, minimum: int, maximum: int = 100_000) -> int:
    """An integer flag in `minimum..maximum`."""
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from exc
    if n < minimum or n > maximum:
        raise argparse.ArgumentTypeError(f"{n} is outside {minimum}..{maximum}")
    return n


def _toolset_arg(value: str) -> str:
    """`--toolset`: a listing name, or a `+` union of curated rosters
    (`coding+tracker`); '' keeps the client's default."""
    from server.operations.toolsets import MCP_TOOLSETS, canonical_toolset, is_toolset

    v = canonical_toolset(value)
    if not v or is_toolset(v):
        return v
    raise argparse.ArgumentTypeError(
        f"{value!r} is not a toolset: one of {', '.join(MCP_TOOLSETS)} or a `+` union "
        "of curated rosters such as coding+tracker"
    )


def _install_mcp_url(server_url: str, toolset: str, schema_profile: str = "") -> str:
    """The MCP URL a client mounts: `<base>/mcp`, plus `?toolset=` when one is
    named and `&schema_profile=` when one is named (the toolset and the schema
    profile ride the URL so one deployment serves a chat client `core` and a
    coding client `coding` with the compact listing)."""
    mcp_url = server_url.rstrip("/") + "/mcp"
    if not schema_profile and CODING_TOOLSET in toolset.split("+"):
        schema_profile = COMPACT_SCHEMA_PROFILE
    query = []
    if toolset:
        query.append(f"toolset={toolset}")
    if schema_profile:
        query.append(f"schema_profile={schema_profile}")
    if query:
        mcp_url += "?" + "&".join(query)
    return mcp_url


def _shell_words(argv: list[str]) -> str:
    """Render argv as one copy-pasteable line: bare words stay bare, anything
    with a space or URL punctuation is double-quoted (works in sh, zsh, and
    PowerShell alike; shlex.join's single quotes do not)."""
    import re as _re

    def _word(a: str) -> str:
        if _re.fullmatch(r"[A-Za-z0-9_./:=+-]+", a):
            return a
        # A `${VAR}` reference is for the client to expand, not the shell:
        # single quotes keep it literal in sh, zsh and PowerShell.
        if "$" in a and "'" not in a:
            return "'" + a + "'"
        return '"' + a.replace('"', '\\"') + '"'

    return " ".join(_word(a) for a in argv)


# Claude Code expands `${VAR}` in an HTTP server's headers at launch, from its
# own environment including its settings.json `env` (verified on 2.1.283),
# which `_install_claude_code_capture` fills with LOOM_API_KEY. So the header it
# stores names the variable and the token never rides `claude mcp add`'s argv
# (visible in `ps`) or a printed command line.
_CLAUDE_CODE_TOKEN_ENV = "LOOM_API_KEY"
_CLAUDE_CODE_AUTH = "Bearer ${" + _CLAUDE_CODE_TOKEN_ENV + "}"
_CLAUDE_CODE_TOKEN_REFERENCE = re.compile(
    r"\$(?:\{" + _CLAUDE_CODE_TOKEN_ENV + r"\}|" + _CLAUDE_CODE_TOKEN_ENV + r"\b)"
)


def _claude_mcp_add_argv(*, name: str, mcp_url: str, bearer: bool = True) -> list[str]:
    """`claude mcp add` for a streamable-HTTP server at user scope — the form
    Claude Code stores in ~/.claude.json. No header without `bearer`."""
    header = ["-H", f"Authorization: {_CLAUDE_CODE_AUTH}"] if bearer else []
    return [
        "claude",
        "mcp",
        "add",
        "--transport",
        "http",
        name,
        mcp_url,
        *header,
        "-s",
        "user",
    ]


def _claude_code_project_block(*, name: str, mcp_url: str, bearer: bool) -> dict[str, Any]:
    """The project-scoped alternative: a `.mcp.json` at the repo root, which
    Claude Code reads for every session started in that directory."""
    entry: dict[str, Any] = {"type": "http", "url": mcp_url}
    if bearer:
        entry["headers"] = {"Authorization": _CLAUDE_CODE_AUTH}
    return {"mcpServers": {name: entry}}


def _plugin_mounts_the_server(force: bool) -> bool:
    """With the loom plugin installed, Claude
    Code already mounts the server from the plugin's `.mcp.json`; a
    user-scope entry on top lists every tool twice and its copy carries no
    code scope. Skip it (and say why) unless --force."""
    from server.cli.doctor_client import claude_plugin_installed

    if force or not claude_plugin_installed(Path.home(), env=os.environ):
        return False
    print(
        "claude-code: the loom plugin is installed and mounts the server itself — not "
        "adding a user-scope entry (it would list every Loom tool twice). Pass --force "
        "to add it anyway."
    )
    return True


def _registration_servers(client: str, path: Path, text: str | None) -> dict[str, Any]:
    import tomllib

    if client == "claude":
        return object_section(load_object(text or "{}"), "mcpServers", path)
    return object_section(tomllib.loads(text or ""), "mcp_servers", path)


def _undo_cli_registration(
    client: str, path: Path, name: str, before: bytes | None, after: bytes | None
) -> None:
    """Restore the named registration, retaining other edits made by the CLI."""
    if before == after:
        return
    if _registration_bytes(path) != after:
        raise OSError("client config changed after the command")
    if after is None:
        if before is not None:
            write_private(path, before.decode("utf-8"), newline="")
        return
    initial = before.decode("utf-8") if before is not None else None
    text = after.decode("utf-8")
    old = _registration_servers(client, path, initial).get(name)
    if _registration_servers(client, path, text).get(name) == old:
        return
    if client == "claude":
        if old is None:
            before_doc = load_object(initial or "{}")
            prune: set[tuple[str, ...]] = (
                {("mcpServers",)} if "mcpServers" not in before_doc else set()
            )
            restored, _ = remove_nested_key(text, ("mcpServers",), name, prune_sections=prune)
        else:
            restored, _ = upsert_nested_key(text, ("mcpServers",), name, old)
        empty = load_object(restored) == {} and not has_json_comments(restored)
    else:
        from server.cli.install_toml import (
            remove_toml_table,
            restore_dotted_toml_table,
            restore_toml_table,
        )

        table = ("mcp_servers", name)
        dotted = restore_dotted_toml_table(initial or "", text, table)
        if dotted is None:
            restored = remove_toml_table(text, table, include_children=True)
            if old is not None and initial is not None:
                restored = restore_toml_table(initial, restored, table)
        else:
            restored = dotted
        empty = not restored.strip()
    if _registration_servers(client, path, restored).get(name) != old:
        raise ValueError("could not safely restore the registration")
    if before is None and empty:
        check_write(path)
        path.unlink(missing_ok=True)
        deleted_path(path)
    else:
        write_private(path, restored, newline="")


def _registration_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _register_server(
    argv: list[str], client: str, path: Path, name: str, url: str
) -> tuple[int, bool]:
    from server.cli.install_receipt import fingerprint

    check_write(path)
    before = _registration_bytes(path)
    confirmed = False
    rc = -1
    try:
        rc = _run_registration(argv, client)
    finally:
        after = _registration_bytes(path)
        observed_write(path, after, registration=(client, name))
        try:
            text = after.decode("utf-8") if after is not None else None
            value = _registration_servers(client, path, text).get(name)
            if isinstance(value, dict) and value.get("url") == url:
                fingerprint(value)
                confirmed = True
        except (TypeError, ValueError, JsoncEditError):
            pass
        if not confirmed or rc != 0:
            try:
                _undo_cli_registration(client, path, name, before, after)
            except (OSError, ValueError, JsoncEditError):
                print(
                    f"WARNING ({client}): could not restore the registration in {path}; "
                    "check the client config before retrying",
                    file=sys.stderr,
                )
    return rc, confirmed


def _run_registration(argv: list[str], client: str) -> int:
    import subprocess

    result = subprocess.run(
        argv, check=False, env=install_cli_environment(client), capture_output=True, text=True
    )
    for output, stream in (
        (getattr(result, "stdout", ""), sys.stdout),
        (getattr(result, "stderr", ""), sys.stderr),
    ):
        if output:
            print(redact_text(output), end="", file=stream)
    return result.returncode


def _install_claude_code_mcp(
    *,
    server_url: str,
    name: str,
    dry_run: bool,
    toolset: str,
    schema_profile: str = "",
    force: bool = False,
    preview: InstallPreview | None = None,
    bearer: bool = True,
) -> bool:
    """Wire Claude Code's MCP entry the way Claude Code itself does it: run
    `claude mcp add … -s user` when the `claude` binary is on PATH, else print
    that exact command for the user to run; print the project `.mcp.json`
    alternative either way. Never writes ~/.claude/mcp.json — Claude Code does
    not read that file."""
    import json as _json
    import shutil

    if _plugin_mounts_the_server(force):
        return True
    mcp_url = _install_mcp_url(server_url, toolset, schema_profile)
    argv = _claude_mcp_add_argv(name=name, mcp_url=mcp_url, bearer=bearer)
    line = _shell_words(
        [
            _install_mcp_url(server_shown(server_url), toolset, schema_profile)
            if word == mcp_url
            else word
            for word in argv
        ]
    )
    claude_bin = shutil.which("claude")
    ok = True
    if preview is not None:
        preview.note(f"claude-code: would run: {line}")
        if claude_bin:
            _preview_claude_code_config(preview, name=name, mcp_url=mcp_url, bearer=bearer)
    if dry_run:
        print(f"would run: {line}")
    elif claude_bin:
        rc, confirmed = _register_server(argv, "claude", claude_config_path(), name, mcp_url)
        if rc == 0 and confirmed:
            print(f"✓ claude-code: registered {name} via `claude mcp add` (user scope)")
        else:
            print(
                f"ERROR (claude-code): `claude mcp add` exited {rc} "
                "without a confirmed registration; re-run it by hand:\n"
                f"    {line}",
                file=sys.stderr,
            )
            ok = False
    else:
        ok = False
        print("claude-code: `claude` is not on PATH — run this once Claude Code is installed:")
        print(f"    {line}")
    print("  or, per project, put this in <repo>/.mcp.json:")
    block = _claude_code_project_block(
        name=name,
        mcp_url=_install_mcp_url(server_shown(server_url), toolset, schema_profile),
        bearer=bearer,
    )
    print("    " + _json.dumps(block, indent=2).replace("\n", "\n    "))
    if bearer:
        print(
            f"  Claude Code reads the token from ${_CLAUDE_CODE_TOKEN_ENV} at launch "
            "(`loom install` writes it into the `env` of its settings.json)."
        )
    return ok


def _codex_mcp_add_argv(*, name: str, mcp_url: str, bearer: bool = True) -> list[str]:
    """`codex mcp add` for a streamable-HTTP server — the form Codex stores as
    `[mcp_servers.<name>]` in ~/.codex/config.toml. No token variable without `bearer`."""
    argv = ["codex", "mcp", "add", name, "--url", mcp_url]
    return [*argv, "--bearer-token-env-var", CODEX_TOKEN_ENV] if bearer else argv


def _codex_config_path() -> Path:
    """The config.toml `codex mcp add` writes: under $CODEX_HOME, else ~/.codex."""
    return codex_config_path()


def _preview_claude_code_config(
    preview: InstallPreview, *, name: str, mcp_url: str, bearer: bool = True
) -> None:
    path = claude_config_path()
    before = preview.read(path)
    entry: dict[str, Any] = {"type": "http", "url": mcp_url}
    if bearer:
        entry["headers"] = {"Authorization": _CLAUDE_CODE_AUTH}
    try:
        after, _ = upsert_nested_key(before or "{}", ("mcpServers",), name, entry)
    except JsoncEditError as exc:
        raise ValueError("cannot preview the Claude Code config safely") from exc
    preview.add(path, before, after, "claude-code")


def _preview_codex_config(
    preview: InstallPreview, path: Path, *, name: str, mcp_url: str, bearer: bool = True
) -> None:
    import tomllib

    existed = path.exists()
    before = path.read_bytes().decode("utf-8") if existed else ""
    try:
        doc = tomllib.loads(before) if before else {}
    except ValueError as exc:
        raise ValueError("cannot preview invalid Codex TOML") from exc
    servers = _toml_table(_toml_table(doc, "mcp_servers"), name)
    missing = [tool for tool in LARGE_REPLY_TOOLS if tool not in _toml_table(servers, "tools")]
    if not servers.keys() & {"url", "command"}:
        separator = "" if before.endswith("\n") or not before else "\n"
        after = before + separator + codex_config_toml(name=name, url=mcp_url, bearer=bearer)
    else:
        import re

        from server.cli.install_toml import _parts

        lines = before.splitlines(keepends=True)
        in_server = False
        found_url = False
        for index, line in enumerate(lines):
            if line.lstrip().startswith("["):
                try:
                    in_server = _parts(line) == ("mcp_servers", name)
                except ValueError:
                    in_server = False
            if in_server and re.match(r"\s*(?:url|[\"']url[\"'])\s*=", line):
                ending = "\r\n" if line.endswith("\r\n") else "\n"
                lines[index] = f"url = {json.dumps(mcp_url)}{ending}"
                found_url = True
        after = "".join(lines)
        if not found_url and servers.get("url") != mcp_url:
            raise ValueError("cannot preview replacement of this Codex server safely")
        if missing:
            after += ("" if after.endswith("\n") else "\n") + codex_tool_tables(name, missing)
    tomllib.loads(after)
    preview.add(path, before if existed else None, after, "codex")


def _toml_table(doc: object, key: str) -> dict[str, Any]:
    value = doc.get(key) if isinstance(doc, dict) else None
    return value if isinstance(value, dict) else {}


def _indented(toml: str) -> str:
    """TOML text indented for the terminal, its blank rows left empty."""
    return "\n".join(f"    {row}" if row else "" for row in toml.strip("\n").splitlines())


def _add_codex_tool_limits(path: Path, name: str) -> None:
    """Append the `[mcp_servers.<name>.tools.<tool>]` output limits `path` lacks,
    leaving every byte already there as it was. A tool's table that is already there
    is the user's and stays. A file that cannot be read, parsed or written, or that
    holds no `[mcp_servers.<name>]` server with a `url` or `command`, is left alone,
    and the warning prints the tables to add by hand: the tables alone would make a
    server entry Codex refuses."""
    import tomllib

    try:
        text = path.read_bytes().decode("utf-8")
        server = _toml_table(_toml_table(tomllib.loads(text), "mcp_servers"), name)
        if not server.keys() & {"url", "command"}:
            raise ValueError(f"it holds no [mcp_servers.{name}] server")
        tools = _toml_table(server, "tools")
        missing = [tool for tool in LARGE_REPLY_TOOLS if tool not in tools]
        if not missing:
            return
        updated = text + ("" if text.endswith("\n") else "\n") + codex_tool_tables(name, missing)
        tomllib.loads(updated)  # the tables must not clash with how the file holds `tools`
        write_private(path, updated, newline="")
    except (OSError, ValueError) as e:  # ValueError: not UTF-8, not TOML, or no server
        print(
            f"WARNING (codex): {path} was not changed ({e}). Add these tables beside the "
            f"[mcp_servers.{name}] server, or Codex cuts a long Loom reply:\n"
            f"{_indented(codex_tool_tables(name))}",
            file=sys.stderr,
        )
        return
    print(f"✓ codex: output limits for {', '.join(missing)} added to {path}")


def _install_codex_mcp(
    *,
    server_url: str,
    name: str,
    dry_run: bool,
    toolset: str,
    preview: InstallPreview | None = None,
    schema_profile: str = "",
    bearer: bool = True,
) -> bool:
    """Wire Codex's MCP entry the way Codex itself does it: run `codex mcp add
    <name> --url … --bearer-token-env-var LOOM_API_KEY` when the `codex` binary
    is on PATH, else print that exact command; print the config.toml form
    either way, and, with `bearer`, an export placeholder for the token Codex needs at
    launch. After `codex mcp add`, the only edit to config.toml is appending the tool
    output limits it lacks: `codex mcp add` takes no flag for them, so a printed command
    is followed by the tables to append."""
    import shutil

    mcp_url = _install_mcp_url(server_url, toolset, schema_profile)
    argv = _codex_mcp_add_argv(name=name, mcp_url=mcp_url, bearer=bearer)
    line = _shell_words(
        [
            _install_mcp_url(server_shown(server_url), toolset, schema_profile)
            if word == mcp_url
            else word
            for word in argv
        ]
    )
    path = _codex_config_path()
    tables = _indented(codex_tool_tables(name))
    then_append = (
        f"  then append to {path} each of these tables it lacks, as `codex mcp add` "
        f"sets no output limit:\n{tables}"
    )
    codex_bin = shutil.which("codex")
    if preview is not None:
        preview.note(f"codex: would run: {line}")
        if codex_bin:
            _preview_codex_config(preview, path, name=name, mcp_url=mcp_url, bearer=bearer)
    ok = True
    if dry_run:
        print(f"would run: {line}")
        print(f"would append to {path} each of these tables it lacks:\n{tables}")
    elif codex_bin:
        rc, confirmed = _register_server(argv, "codex", path, name, mcp_url)
        if rc == 0 and confirmed:
            print(f"✓ codex: registered {name} via `codex mcp add` ({path})")
            _add_codex_tool_limits(path, name)
        else:
            print(
                f"ERROR (codex): `codex mcp add` exited {rc} "
                "without a confirmed registration; re-run it by hand:\n"
                f"    {line}\n{then_append}",
                file=sys.stderr,
            )
            ok = False
    else:
        ok = False
        print("codex: `codex` is not on PATH — run this once Codex is installed:")
        print(f"    {line}\n{then_append}")
    print(f"  or put this in {path}:")
    shown_url = _install_mcp_url(server_shown(server_url), toolset, schema_profile)
    print(_indented(codex_config_toml(name=name, url=shown_url, bearer=bearer)))
    if bearer:
        print(
            f"  Codex reads the token from ${CODEX_TOKEN_ENV} at launch; add to your shell profile:"
        )
        print(f'    export {CODEX_TOKEN_ENV}="<token>"')
        print("  Replace <token> with your Loom token before saving.")
    return ok


def _install_codex_capture(
    server_url: str,
    token: str,
    *,
    dry_run: bool,
    record_sessions: RecordSessions,
    preview: InstallPreview | None = None,
) -> bool:
    """The Codex capture plugin (hooks + skills) reads its server URL and token from
    ~/.loom/config.json (`write_loom_config`), with `record_sessions` when the flag or the
    person answered it; then print the two plugin commands, since this CLI cannot run
    `codex plugin add` itself. False, after its ERROR line, when config.json cannot be read
    as a JSON object."""
    if not write_loom_config(
        server_url,
        token or None,
        label="codex capture",
        dry_run=dry_run,
        record_sessions=record_sessions,
        preview=preview,
    ):
        return False
    print("  then install the capture plugin (hooks + skills):")
    print("    codex plugin marketplace add ClickHouse/loom")
    print("    codex plugin add loom@loom")
    return True


def _install_entry(client: str, url: str, token: str) -> dict[str, Any]:
    """The MCP entry `loom install` writes for `client`: the token mint's, Copilot CLI's
    own, and, for a client whose code hook it installs, an `X-Loom-Client` header naming
    the client, so the server attributes the client's MCP calls. No other writer adds
    that header, so `--remove` takes out only an entry that carries it. An empty `token`
    leaves the bearer out."""
    if client == "copilot":
        entry: dict[str, Any] = {"type": "http", "url": url}
        if token:
            entry["headers"] = {"Authorization": f"Bearer {token}"}
        entry["tools"] = ["*"]
    else:
        entry = mcp_entry(client, url, token)
    if client in HOOK_INSTALL_CLIENTS:
        headers = cast(dict[str, str], entry.get("headers", {}))
        entry["headers"] = {**headers, "X-Loom-Client": client}
    return entry


def _print_jsonc_manual(
    client: str,
    path: Path,
    section: str,
    name: str,
    entry: dict[str, Any],
    masked: str,
    reason: str,
) -> None:
    """The file stays as it was. The entry is what the user pastes by hand, with
    `masked` in place of its token."""
    import json as _json

    preview = _install_entry(client, str(entry["url"]), masked)
    rendered = _json.dumps({name: preview}, indent=2)
    replace = f"\nReplace {masked} with your Loom token before saving." if masked else ""
    print(
        f"ERROR ({client}): {path} could not be merged ({reason}). The file was not changed.\n"
        f'Add this under "{section}" in that file:\n{rendered}{replace}',
        file=sys.stderr,
    )


def _install_jsonc(
    client: str,
    cfg_path: Path,
    sections: tuple[str, ...],
    name: str,
    entry: dict[str, Any],
    *,
    dry_run: bool,
    shown_url: str,
    preview: InstallPreview | None = None,
    masked: str,
) -> bool:
    """Merge the entry under `sections` (Zed's `context_servers`, OpenCode's
    `mcp.servers`) without a full rewrite, so the file's comments and trailing
    commas stay. A dry run prints `shown_url` in place of the entry's address, and
    `masked` in place of its token."""
    import json as _json

    changes: dict[str, Any] = {
        name: _install_entry(client, shown_url, masked) if dry_run else entry
    }
    for key in reversed(sections):
        changes = {key: changes}
    section = ".".join(sections)
    existed = cfg_path.exists()
    if not existed:
        rendered = _json.dumps(changes, indent=2) + "\n"
        if preview is not None:
            preview.add(cfg_path, None, rendered, client)
        if dry_run:
            print_dry_run(cfg_path, changes)
            return True
        write_private(cfg_path, rendered, newline="")
        print(f"✓ {client}: wrote {name} → {cfg_path}")
        return True
    try:
        original = cfg_path.read_bytes().decode("utf-8")
    except (UnicodeDecodeError, OSError) as exc:
        _print_jsonc_manual(
            client, cfg_path, section, name, entry, masked, f"could not read it ({exc})"
        )
        return False
    try:
        rendered, changed = upsert_nested_key(original, sections, name, entry)
    except JsoncEditError as exc:
        _print_jsonc_manual(client, cfg_path, section, name, entry, masked, exc.reason)
        return False
    if preview is not None:
        preview.add(cfg_path, original, rendered, client)
    if dry_run:
        if changed:
            print_dry_run(cfg_path, changes)
        else:
            print(f"unchanged: {cfg_path}")
        return True
    if not changed:
        print(f"✓ {client}: {name} already set → {cfg_path}")
        return True
    write_private(cfg_path, rendered, newline="")
    print(f"✓ {client}: wrote {name} → {cfg_path}")
    return True


def _install_one(
    client: str,
    *,
    token: str,
    server_url: str,
    name: str,
    dry_run: bool,
    toolset: str = "",
    schema_profile: str = "",
    force: bool = False,
    preview: InstallPreview | None = None,
    planned_path: Path | None = None,
) -> bool:
    """Splice the Loom MCP entry into ONE client's config — atomic merge (temp
    file + rename), never clobbers unrelated keys. Prints its own success/error
    line and returns True on success so the caller can aggregate across clients
    without one bad config aborting the rest. Claude Code has no such file; it
    goes through `claude mcp add`."""
    import json as _json

    # Coding agents default to the coding toolset and the compact schema, as the
    # dashboard and the token setup give them.
    toolset = toolset or (CODING_TOOLSET if client in _CODING_INSTALL_CLIENTS else "")
    if not schema_profile and client in _CODING_INSTALL_CLIENTS:
        schema_profile = COMPACT_SCHEMA_PROFILE
    if client == "claude-code":
        return _install_claude_code_mcp(
            server_url=server_url,
            name=name,
            bearer=bool(token),
            dry_run=dry_run,
            toolset=toolset,
            schema_profile=schema_profile,
            force=force,
            preview=preview,
        )
    if client == "codex":
        return _install_codex_mcp(
            server_url=server_url,
            name=name,
            bearer=bool(token),
            dry_run=dry_run,
            toolset=toolset,
            preview=preview,
            schema_profile=schema_profile,
        )
    section = config_key(client)
    cfg_path = resolve_install_path(client)
    if planned_path is not None and cfg_path != planned_path:
        raise OSError(f"{cfg_path}: selected config path changed during install; retry")
    mcp_url = _install_mcp_url(server_url, toolset, schema_profile)
    entry = _install_entry(client, mcp_url, token)
    # What a printed entry holds for the token: nothing when the entry carries none.
    masked = "<token>" if token else ""
    # What a dry run prints for the address: no `user:password@`, query or fragment.
    shown_url = _install_mcp_url(server_shown(server_url), toolset, schema_profile)
    if client in ("zed", "opencode"):
        return _install_jsonc(
            client,
            cfg_path,
            config_path_keys(client),
            name,
            entry,
            dry_run=dry_run,
            shown_url=shown_url,
            preview=preview,
            masked=masked,
        )

    existing: dict[str, Any] = {}
    existed = cfg_path.exists()
    before_text = ""
    if existed:
        before_text = cfg_path.read_text(encoding="utf-8")
        text = before_text
        try:
            existing = _json.loads(text)
            if not isinstance(existing, dict):
                print(
                    f"ERROR ({client}): {cfg_path} top level is not a JSON "
                    f"object; refusing to overwrite — inspect/delete it first.",
                    file=sys.stderr,
                )
                return False
        except _json.JSONDecodeError as e:
            if has_json_comments(text):
                # Rewriting would drop the comments, so write nothing and hand the entry over.
                replace = " (replace <token> with your Loom token)" if masked else ""
                print(
                    f"ERROR ({client}): {cfg_path} holds comments, which `loom install` "
                    f"cannot keep when it rewrites the file; nothing was written. Add this "
                    f"under {section!r} yourself{replace}:",
                    file=sys.stderr,
                )
                snippet = _json.dumps({name: _install_entry(client, mcp_url, masked)}, indent=2)
                print(snippet, file=sys.stderr)
                return False
            print(
                f"ERROR ({client}): {cfg_path} is not valid JSON ({e}); "
                f"fix or delete it and re-run.",
                file=sys.stderr,
            )
            return False

    section_map = object_section(existing, section, cfg_path)
    section_map[name] = entry
    existing[section] = section_map
    rendered = _json.dumps(existing, indent=2) + "\n"

    if preview is not None:
        preview.add(cfg_path, before_text if existed else None, rendered, client)
    if dry_run:
        print_dry_run(cfg_path, {section: {name: _install_entry(client, shown_url, masked)}})
        return True

    write_private(cfg_path, rendered)
    print(f"✓ {client}: wrote {name} → {cfg_path}")
    return True


def _claude_value_uses_token(value: object) -> bool:
    if isinstance(value, str):
        return _CLAUDE_CODE_TOKEN_REFERENCE.search(value) is not None
    if isinstance(value, dict):
        return any(_claude_value_uses_token(item) for item in value.values())
    if isinstance(value, list):
        return any(_claude_value_uses_token(item) for item in value)
    return False


def _claude_config_text(preview: InstallPreview | None = None) -> str | None:
    path = claude_config_path()
    if preview is not None:
        return preview.read(path)
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _claude_registrations_using_token(text: str | None) -> list[str]:
    if not text:
        return []
    from server.cli.jsonc_edit import JsoncEditError, load_object

    try:
        doc = load_object(text)
    except (JsoncEditError, ValueError):
        return []
    servers = doc.get("mcpServers") if isinstance(doc, dict) else None
    if not isinstance(servers, dict):
        return []
    return sorted(str(name) for name, entry in servers.items() if _claude_value_uses_token(entry))


def _claude_settings_token() -> tuple[bool, object]:
    try:
        doc = json.loads(claude_settings_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return False, None
    env = doc.get("env") if isinstance(doc, dict) else None
    if not isinstance(env, dict) or _CLAUDE_CODE_TOKEN_ENV not in env:
        return False, None
    return True, env[_CLAUDE_CODE_TOKEN_ENV]


def _claude_key_conflict(name: str, token: str) -> str | None:
    users = [
        server
        for server in _claude_registrations_using_token(_claude_config_text())
        if server != name
    ]
    if not users:
        return None
    present, current = _claude_settings_token()
    if present == bool(token) and (not present or current == token):
        return None
    return (
        f"claude-code: existing MCP server(s) {', '.join(users)} use "
        f"${{{_CLAUDE_CODE_TOKEN_ENV}}}; refusing to change the shared setting "
        "(remove them or use their server name)"
    )


def _refuse_shared_claude_key(args: argparse.Namespace, token: str, clients: list[str]) -> bool:
    if "claude-code" not in clients:
        return False
    conflict = _claude_key_conflict(getattr(args, "name", "loom"), token)
    if conflict is None:
        return False
    print(f"ERROR: {conflict}", file=sys.stderr)
    return True


def _claude_capture_token_guard(
    token: str, preview: InstallPreview | None, name: str, mcp_failed: bool
) -> bool:
    if token:
        return False
    users = _claude_registrations_using_token(_claude_config_text(preview))
    if not mcp_failed:
        users = [server for server in users if server != name]
    if not users:
        return False
    print(
        f"claude-code: kept {_CLAUDE_CODE_TOKEN_ENV} for existing MCP server(s) {', '.join(users)}",
        file=sys.stderr,
    )
    return True


def _install_claude_code_capture(
    server_url: str,
    token: str,
    *,
    dry_run: bool,
    record_sessions: bool | None = None,
    preview: InstallPreview | None = None,
    name: str = "loom",
    mcp_failed: bool = False,
) -> bool:
    """Configure the Claude Code capture *plugin* (conversation hooks) by
    writing LOOM_BASE_URL + LOOM_API_KEY into Claude Code's settings.json `env`,
    which the plugin's hooks inherit. The MCP entry written above is the separate
    tools surface; this is what turns on background conversation capture. The
    plugin itself installs via `claude plugin install` (this CLI can't run it), so
    that's printed as the final step, with the complete endpoint as its
    `server_url`: the plugin's hooks follow that option, not LOOM_BASE_URL.
    namespace/org come from the token. Without a token, for a server without sign-in,
    a LOOM_API_KEY an earlier install left there is taken out: it can be another server's.

    No question is asked here: the plugin's `record_sessions` option asks at
    `claude plugin install`. An answer given as `--record-sessions` or
    `--no-record-sessions` goes into the printed install line, and into the `env` as
    LOOM_RECORD_SESSIONS, which the hooks read before the option, so it holds even if
    the printed line is changed."""
    import json as _json

    from server.cli.doctor_client import plugin_endpoint

    path = claude_settings_path()
    existing: dict[str, Any] = {}
    existed = path.exists()
    before_text = ""
    if existed:
        try:
            before_text = path.read_text(encoding="utf-8")
            with path.open("r", encoding="utf-8") as f:
                existing = _json.load(f)
            if not isinstance(existing, dict):
                print(
                    f"ERROR (claude-code capture): {path} top level is not a "
                    f"JSON object; skipping the plugin env config.",
                    file=sys.stderr,
                )
                return False
        except _json.JSONDecodeError as e:
            print(
                f"ERROR (claude-code capture): {path} is not valid JSON ({e}); "
                f"skipping the plugin env config.",
                file=sys.stderr,
            )
            return False

    if _claude_capture_token_guard(token, preview, name, mcp_failed):
        return True

    env = object_section(existing, "env", path)
    env["LOOM_BASE_URL"] = server_url.rstrip("/")
    shown = {"LOOM_BASE_URL": server_shown(env["LOOM_BASE_URL"])}
    dropped = False
    if token:
        env["LOOM_API_KEY"] = token
        shown["LOOM_API_KEY"] = "<token>"
    else:
        dropped = env.pop("LOOM_API_KEY", None) is not None
    configs = [f"server_url={plugin_endpoint(server_shown(server_url))}"]
    if record_sessions is not None:
        word = "true" if record_sessions else "false"
        env["LOOM_RECORD_SESSIONS"] = shown["LOOM_RECORD_SESSIONS"] = word
        configs.append(f"record_sessions={word}")
    existing["env"] = env
    rendered = _json.dumps(existing, indent=2) + "\n"

    if preview is not None:
        preview.add(path, before_text if existed else None, rendered, "claude-code capture")
    if dry_run:
        print_dry_run(path, {"env": shown})
    else:
        write_private(path, rendered)
        print(f"✓ claude-code capture: wrote {' + '.join(shown)} → {path} (env)")
    if dropped:
        would = "would remove" if dry_run else "removed"
        print(f"  {would} the LOOM_API_KEY of an earlier install from it")
    print("  then install the capture plugin (hooks):")
    print("    claude plugin marketplace add ClickHouse/loom")
    print("    claude plugin marketplace update loom")
    options = " ".join(f'--config "{c}"' for c in configs)
    print(f"    claude plugin install clickhouse-loom@loom {options}")
    return True


_INSTALL_HELP = (
    "Wire Loom into a local AI client's config. Writes the MCP server block "
    "into the client's config file (Claude Desktop, Cursor (Grok Build), VS Code, Gemini CLI, "
    "GitHub Copilot CLI, OpenCode and others), atomically, merging with anything already "
    "there; for Claude Code it runs (or prints) `claude mcp add` and for Codex `codex mcp "
    "add`. For Cursor (Grok Build), GitHub Copilot CLI, Gemini CLI and OpenCode it also "
    "installs the code hook (macOS and Linux; Node 18 or newer, except for OpenCode), which "
    "answers whole-file reads and one-file symbol searches from the code index. `--remove` "
    "takes out what it added. Restart the client afterwards."
)


def _add_install_flags(p_install: argparse.ArgumentParser) -> None:
    """`loom install`'s flags (kept out of `main`, which is at its length
    baseline)."""
    p_install.add_argument(
        "--client",
        nargs="+",
        default=None,
        choices=list(INSTALL_CLIENTS),
        help="Which client(s) to wire (cursor is Cursor (Grok Build)). Omit to auto-detect "
        "and wire every supported client found on this machine.",
    )
    p_install.add_argument(
        "--hook",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="The code hook of cursor, copilot, gemini and opencode. A client named with "
        "--client gets it unless --no-hook; auto-detect asks on a terminal, and --hook "
        "installs it for every detected client without asking.",
    )
    p_install.add_argument(
        "--remove",
        action="store_true",
        help="Remove what `loom install` added for one or more clients, using the install "
        "receipt: MCP entries, env keys, hook entries, CLI-managed servers, captured "
        "wrappers and code-hook bundles. ~/.loom/token stays.",
    )
    p_install.add_argument(
        "--all",
        action="store_true",
        help="With --remove, remove every client recorded in the install receipt.",
    )
    p_install.add_argument(
        "--purge-config",
        action="store_true",
        help="With --remove, also remove Loom's keys from ~/.loom/config.json even while "
        "other clients remain.",
    )
    p_install.add_argument(
        "--server-url",
        default=None,
        help=f"Loom server URL (default LOOM_BASE_URL, else {DEFAULT_BASE_URL}).",
    )
    p_install.add_argument(
        "--token",
        default=None,
        help=(
            "JWT to embed in the client config. Defaults to LOOM_API_KEY, then "
            "~/.loom/token. Use `loom mint-token` to generate one. Not needed for a server on "
            "this machine that runs without sign-in."
        ),
    )
    p_install.add_argument(
        "--name",
        default=None,
        help="Server name: the key under mcpServers (cursor) or servers (vscode), "
        "and the name `claude mcp add` / `codex mcp add` registers.",
    )
    p_install.add_argument(
        "--toolset",
        default="",
        type=_toolset_arg,
        help=(
            "MCP toolset the client lists, as `?toolset=` on the URL; when omitted, "
            f"`{CODING_TOOLSET}` for {', '.join(sorted(_CODING_INSTALL_CLIENTS))}, else the "
            "server default (LOOM_MCP_TOOLSET)."
        ),
    )
    p_install.add_argument(
        "--schema-profile",
        default="",
        type=_schema_profile_arg,
        help=(
            "MCP schema profile, as `?schema_profile=` on the URL. When omitted, compact "
            f"for {', '.join(sorted(_CODING_INSTALL_CLIENTS))} and for a coding toolset; "
            "standard or full keeps the longer schemas. The Claude Code and Codex plugins "
            "keep schema_profile=plugin on their own endpoint."
        ),
    )
    p_install.add_argument(
        "--shunt-max-lines",
        default=None,
        type=lambda value: _bounded_int(value, minimum=0),
        help=(
            "Write shunt_max_lines to ~/.loom/config.json: a whole-file read of at most this "
            "many lines runs locally. LOOM_SHUNT_MAX_LINES overrides the file. Default 800."
        ),
    )
    p_install.add_argument(
        "--shunt-read-cap",
        default=None,
        type=lambda value: _bounded_int(value, minimum=0),
        help=(
            "Write shunt_read_cap to ~/.loom/config.json: a ranged read longer than this many "
            "lines is answered from the index. 0 leaves ranged reads local. "
            "LOOM_SHUNT_READ_CAP overrides the file."
        ),
    )
    p_install.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be written without touching the file.",
    )
    p_install.add_argument(
        "--diff",
        action="store_true",
        help="Print a redacted unified diff of every file an install would create or "
        "change, without writing anything (implies --dry-run).",
    )
    p_install.add_argument(
        "--force",
        action="store_true",
        help="claude-code: add the user-scope MCP entry even when the loom plugin is "
        "installed (it mounts the server itself; both = every tool listed twice). "
        "With --remove: remove a receipt-tracked entry the user changed since install.",
    )
    p_install.add_argument(
        "--record-sessions",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Keep full session transcripts in a namespace that is yours alone "
        "(record_sessions). claude-code: set in the plugin's option and its settings env; "
        "codex: set in ~/.loom/config.json; cursor: installs the transcript capture hook "
        "when this run installs Cursor's code hook (named with --client, or chosen with "
        "--hook or a yes on auto-detect). "
        "Unset, Codex and Cursor ask on a terminal and Claude Code asks at `claude plugin "
        "install`.",
    )


def main(argv: list[str]) -> int:
    """Install edits local client configuration, so no server parser or wiring is needed."""
    parser = argparse.ArgumentParser(prog="loom install")
    _add_install_flags(parser)
    return _cmd_install(parser.parse_args(argv))


def printed_server(
    server_url: str, home: Path | None = None, env: Mapping[str, str] | None = None
) -> list[str]:
    """How a `loom install` line printed for the person to run next names `server_url`:
    no word when a run given no `--server-url` resolves that server now. The pasted
    command stores the address it names, so an address that cannot be printed whole (it
    holds `user:password@`, a query or a fragment) is `SERVER_PLACEHOLDER`: the option
    is never left out, and `loom install` refuses the word until the person writes the
    address in its place."""
    server = server_url.rstrip("/")
    if server == resolve_server_url(None, home, env)[0]:
        return []
    return option("--server-url", server_stored(server))


def printed_token(
    token: str, home: Path | None = None, env: Mapping[str, str] | None = None
) -> list[str]:
    """`--token` with `TOKEN_PLACEHOLDER`, the last words of a printed `loom install`
    line, unless a run given no `--token` resolves `token` now, no token included: the
    pasted command would store another token, or stop for want of one. `loom install`
    refuses the word until the person writes the token in its place. The token is never
    printed. The saved token is only compared, so one a header cannot carry is refused by
    the run that resolves it, not here."""
    saved = found_token(None, home, env)[0]
    return [] if saved == token else option("--token", TOKEN_PLACEHOLDER)


def _carried(args: argparse.Namespace, token: str) -> list[str]:
    """The words a `loom install` line this run prints carries after its own, so that,
    run as printed, it writes the entry this run writes: the `--server-url`, `--name`
    and `--toolset` that are not what a run given none uses, then `printed_token`. Read
    before this run's first write. The token is never printed."""
    words = printed_server(args.server_url)
    if args.name != "loom":
        words += option("--name", args.name)
    if args.toolset:
        words += option("--toolset", args.toolset)
    if getattr(args, "schema_profile", ""):
        words += option("--schema-profile", args.schema_profile)
    if getattr(args, "shunt_max_lines", None) is not None:
        words += option("--shunt-max-lines", str(args.shunt_max_lines))
    if getattr(args, "shunt_read_cap", None) is not None:
        words += option("--shunt-read-cap", str(args.shunt_read_cap))
    return [*words, *printed_token(token)]


def _validate_parent_sections(client: str, mcp_path: Path) -> None:
    """Reject invalid ancestors before any installer can write the shared document."""
    from server.cli.jsonc_edit import load_object

    if client == "codex":
        return
    paths = (
        [(claude_config_path(), ("mcpServers",)), (mcp_path, ("env",))]
        if client == "claude-code"
        else [(mcp_path, config_path_keys(client))]
    )
    for path, sections in paths:
        if not path.exists():
            continue
        try:
            document = load_object(path.read_bytes().decode("utf-8"))
        except JsoncEditError:
            continue  # The client's reader reports syntax errors without rewriting it.
        for section in sections:
            document = object_section(document, section, path)


def _check_install_conflicts(
    args: argparse.Namespace,
    *,
    token: str,
    clients: list[str],
    mcp_paths: dict[str, Path],
    hook: bool | None,
    carried: list[str],
) -> bool:
    import contextlib
    import io

    from server.cli.install_receipt import ReceiptError, ReceiptRecorder

    args._mcp_paths = mcp_paths
    if _refuse_shared_claude_key(args, token, clients):
        return False
    planned_args = argparse.Namespace(**vars(args))
    planned_args.dry_run = True
    planned_args._blocked_mcp = set()
    try:
        for client in clients:
            try:
                _validate_parent_sections(client, mcp_paths[client])
            except (OSError, ValueError) as exc:
                planned_args._blocked_mcp.add(client)
                if client in ("zed", "opencode"):
                    path = mcp_paths[client]
                    reason = str(exc)
                    prefix = f"{path}: "
                    if reason.startswith(prefix):
                        reason = reason[len(prefix) :]
                    suffix = "; the file was not changed"
                    if reason.endswith(suffix):
                        reason = reason[: -len(suffix)]
                    toolset = args.toolset or (
                        CODING_TOOLSET if client in _CODING_INSTALL_CLIENTS else ""
                    )
                    schema_profile = getattr(args, "schema_profile", "") or (
                        COMPACT_SCHEMA_PROFILE if client in _CODING_INSTALL_CLIENTS else ""
                    )
                    entry = _install_entry(
                        client, _install_mcp_url(args.server_url, toolset, schema_profile), token
                    )
                    _print_jsonc_manual(
                        client,
                        path,
                        ".".join(config_path_keys(client)),
                        args.name,
                        entry,
                        "<token>" if token else "",
                        reason,
                    )
                else:
                    print(f"ERROR ({client}): {redact_text(str(exc), (token,))}", file=sys.stderr)
        for _attempt in range(2):
            preview = InstallPreview()
            recorder = ReceiptRecorder(preview=preview)
            recorder.snapshot_paths(mcp_paths)
            errors = io.StringIO()
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(errors),
            ):
                mcp_failed, hook_failed = _perform_install(
                    planned_args,
                    token=token,
                    clients=clients,
                    hook=hook,
                    carried=carried,
                    record_sessions=getattr(args, "record_sessions", None),
                    preview=preview,
                )
            failed_cli = (mcp_failed & {"claude-code", "codex"}) - planned_args._blocked_mcp
            if "codex" in failed_cli and not args.dry_run and recorder.can_apply_codex(args.name):
                failed_cli.remove("codex")
            if not failed_cli:
                break
            planned_args._blocked_mcp.update(failed_cli)
            for client in sorted(failed_cli):
                print(
                    f"ERROR ({client}): could not safely preview CLI registration; "
                    "skipping this client",
                    file=sys.stderr,
                )
        args._blocked_mcp = planned_args._blocked_mcp
        recorder.check_hook_drift()
        recorder.collect(
            [client for client in clients if client not in args._blocked_mcp],
            server_url=args.server_url,
            name=args.name,
            toolset=args.toolset,
            mcp_failed=mcp_failed,
            hook_failed=hook_failed,
            record_sessions=getattr(args, "record_sessions", None),
            force=bool(getattr(args, "force", False)),
            replace_claude_env=not token,
        )
        recorder.conflicts.extend(
            f"{file.path}: is a symbolic link; left as it is"
            for file in preview.files
            if file.path.is_symlink()
        )
    except (OSError, TypeError, ValueError, ReceiptError) as exc:
        print(
            f"ERROR: could not check install ownership ({redact_text(str(exc), (token,))})",
            file=sys.stderr,
        )
        return False
    args._install_plan = (preview, mcp_failed, hook_failed, errors.getvalue())
    for conflict in recorder.conflicts:
        print(f"ERROR: {conflict}", file=sys.stderr)
    return not recorder.conflicts


_UNREADABLE = object()


def _stored_record_sessions() -> object:
    try:
        config = json.loads(loom_config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return _UNREADABLE
    return config.get("record_sessions") if isinstance(config, dict) else None


def _hook_state_key(client: str) -> str:
    state = install_hooks.hook_state(client)
    return str(state.bundle) if state.bundle else ""


def _install_decisions(
    args: argparse.Namespace, token: str, clients: list[str], hook: bool | None
) -> None:
    hook_states: dict[str, str] = {}

    def note_hook_prompt(client: str) -> None:
        hook_states[client] = _hook_state_key(client)

    args._chosen_clients = install_hooks.chosen_clients(
        clients,
        named=bool(args.client),
        hook=hook,
        dry_run=args.dry_run,
        carried=_carried(args, token),
        on_prompt=note_hook_prompt,
    )
    sessions = RecordSessions(
        getattr(args, "record_sessions", None),
        [client for client in clients if client != "cursor" or client in args._chosen_clients],
    )
    answers = {}
    decision_states: dict[str, object] = {}
    explicit_flag = sessions.flag
    if not args.dry_run and sys.stdin.isatty():
        states: dict[str, object] = {}
        for client in sessions.clients:
            states[client] = (
                install_hooks.cursor_capture_installed()
                if client == "cursor"
                else _stored_record_sessions()
            )
        for client in sessions.clients:
            state = states[client]
            stored: object
            if client == "cursor":
                stored = True if state else None
            else:
                if state is _UNREADABLE:
                    continue  # The locked config writer reports unreadable configuration.
                stored = state
            answer = sessions.answer(client, stored, dry_run=False)
            if answer is not None:
                answers[client] = answer
                if explicit_flag is None:
                    decision_states[client] = state
            if not isinstance(stored, bool) and sessions.flag is None:
                break
    args._record_sessions_answers = answers
    args._decision_states = decision_states
    args._hook_decision_states = hook_states
    args._recording_decided = True


def _decisions_changed(args: argparse.Namespace) -> bool:
    for client, expected in getattr(args, "_decision_states", {}).items():
        current = (
            install_hooks.cursor_capture_installed()
            if client == "cursor"
            else _stored_record_sessions()
        )
        if current != expected:
            return True
    chosen = set(getattr(args, "_chosen_clients", []))
    for client, expected in getattr(args, "_hook_decision_states", {}).items():
        if client in chosen and _hook_state_key(client) != expected:
            return True
    return False


def _on_this_machine(server_url: str) -> bool:
    """Whether the address names this machine by `localhost` or a loopback address."""
    from urllib.parse import urlsplit

    from server.core.hosts import is_loopback_host

    try:
        return is_loopback_host(urlsplit(server_url).hostname or "")
    except ValueError:  # an address no request can go to
        return False


# The read `install.sh` checks a new server with. A server without sign-in answers it to a
# caller with no token, whether or not it fills in an org and namespace of its own.
_SIGN_IN_PROBE = (
    "memory.get",
    {"org": "dev", "namespace": "local", "agent": "-", "memory_key": "loom/installer-check"},
)
_SIGN_IN_PROBE_S = 10.0  # not a setting: caps one local read by the installer before sign-in


def _needs_token(server_url: str) -> str:
    """Why an install that found no token cannot go on without one; '' for a server on
    this machine that answers a read sent without a token. A server anywhere else needs
    one and is not asked: open to its network, it is no server to leave unsigned."""
    if not _on_this_machine(server_url):
        return "--token is required"
    op, body = _SIGN_IN_PROBE
    status, answer = post_op(server_url, op, body, "", _SIGN_IN_PROBE_S, direct=True)
    if status == 200:
        return ""
    shown = server_shown(server_url)
    if status in (401, 403):
        return f"{shown} has sign-in on, so --token is required"
    if status == 0:
        why = f"{shown} did not answer ({answer.get('detail')})"
    else:
        why = f"{shown} answered HTTP {status}"
    return (
        "--token is required unless the server runs without sign-in, which could not be "
        f"checked: {why}. Start the server and run this again, or give a token"
    )


def _cmd_install(args: argparse.Namespace) -> int:
    """Wire Loom into one, several, or all detected AI clients. With no
    --client, auto-detects every supported editor present and wires them in a
    single pass; a per-client failure is reported and does not abort the rest.
    """
    if placeholder_left(args):
        return 2
    if getattr(args, "remove", False):
        return _cmd_remove(args)
    args.name = getattr(args, "name", None) or "loom"
    implicit_url = getattr(args, "server_url", None) is None
    args.server_url = getattr(args, "server_url", None) or default_base_url()
    if getattr(args, "diff", False):
        return _cmd_install_diff(args)
    if agent_mode():
        # Any token installed here would become the hooks' LOOM_API_KEY and stand
        # in for the agent's own; its exchanged token lives minutes.
        print(
            "ERROR: not installing in agent mode: the plugin's hooks exchange this agent's "
            "workload token themselves, and an installed token would replace it. To install "
            "a person's token, unset LOOM_CLIENT_ID first.",
            file=sys.stderr,
        )
        return 2
    hook = getattr(args, "hook", None)
    waiting = [
        c
        for c in args.client or ()
        if c in HOOK_INSTALL_CLIENTS and not HOOK_CLIENTS[c].allow_verified
    ]
    if hook and waiting:
        for client in waiting:
            print(f"ERROR: {install_hooks.not_verified_line(client)}", file=sys.stderr)
        return 2
    token, _ = resolve_token(args.token)
    if not token and (why := _needs_token(args.server_url)):
        print(
            f"ERROR: {why} (or set LOOM_API_KEY, or save one to ~/.loom/token). "
            "Use `loom mint-token --subject you@example.com --org default "
            "--namespaces my-ns --roles writer` to generate one.",
            file=sys.stderr,
        )
        return 2
    if not token:
        print(
            f"{server_shown(args.server_url)} runs without sign-in: installing with no token. "
            "The MCP tools work; the code hook and the capture plugins do nothing until a "
            "token is saved."
        )

    clients = list(args.client) if args.client else _detect_installed_clients()
    if not clients:
        print(
            "No supported AI clients detected (looked for: "
            + ", ".join(INSTALL_CLIENTS)
            + "). Pass --client <name> to wire one explicitly.",
            file=sys.stderr,
        )
        return 5
    if not args.client:
        print("Auto-detected client(s): " + ", ".join(clients))

    _install_decisions(args, token, clients, hook)
    try:
        with install_lock(dry_run=args.dry_run):
            if (implicit_url and default_base_url() != args.server_url) or (
                args.token is None and resolve_token(None)[0] != token
            ):
                print(
                    "ERROR: saved connection settings changed while prompting; retry install",
                    file=sys.stderr,
                )
                return 1
            if _decisions_changed(args):
                print(
                    "ERROR: install settings changed while prompting; retry install",
                    file=sys.stderr,
                )
                return 1
            return _install_selected(args, token, clients, hook)
    except InstallLockError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _install_selected(
    args: argparse.Namespace, token: str, clients: list[str], hook: bool | None
) -> int:
    carried = _carried(args, token)
    mcp_paths = {client: resolve_install_path(client) for client in clients}
    recorder = None
    if not args.dry_run:
        from server.cli.install_receipt import ReceiptError, ReceiptRecorder

        try:
            recorder = ReceiptRecorder()
            recorder.snapshot_paths(mcp_paths)
        except (OSError, ReceiptError) as exc:
            print(f"ERROR: could not prepare install receipt ({exc})", file=sys.stderr)
            return 1
    if not _check_install_conflicts(
        args, token=token, clients=clients, mcp_paths=mcp_paths, hook=hook, carried=carried
    ):
        return 1
    deferred_prunes: list[Callable[[], None]] = []
    if recorder is not None:
        with recorder.watch_writes():
            mcp_failed, hook_failed = _perform_install(
                args,
                token=token,
                clients=clients,
                hook=hook,
                carried=carried,
                record_sessions=getattr(args, "record_sessions", None),
                deferred_prunes=deferred_prunes,
            )
    else:
        mcp_failed, hook_failed = _perform_install(
            args,
            token=token,
            clients=clients,
            hook=hook,
            carried=carried,
            record_sessions=getattr(args, "record_sessions", None),
        )
    if recorder is not None:
        try:
            with recorder.watch_writes():
                for prune in deferred_prunes:
                    prune()
            recorder.collect(
                [client for client in clients if client not in args._blocked_mcp],
                server_url=args.server_url,
                name=args.name,
                toolset=args.toolset,
                mcp_failed=mcp_failed,
                hook_failed=hook_failed,
                record_sessions=getattr(args, "record_sessions", None),
                force=bool(getattr(args, "force", False)),
                replace_claude_env=not token,
            )
        except (OSError, TypeError, ValueError, ReceiptError) as exc:
            recorder.rollback()
            print(
                f"ERROR: could not save install receipt ({redact_text(str(exc), (token,))})",
                file=sys.stderr,
            )
            return 1
    return _install_summary(
        clients, mcp_failed, hook_failed, server_url=args.server_url, dry_run=args.dry_run
    )


def _capture_codex(
    args: argparse.Namespace,
    token: str,
    active: list[str],
    sessions: RecordSessions,
    preview: InstallPreview | None,
) -> tuple[bool | None, bool]:
    if "codex" not in active:
        return None, True
    try:
        config = _install_codex_capture(
            args.server_url,
            token,
            dry_run=args.dry_run,
            record_sessions=sessions,
            preview=preview,
        )
        return config, bool(config)
    except (OSError, ValueError) as exc:
        print(f"ERROR (codex capture): {redact_text(str(exc), (token,))}", file=sys.stderr)
        # Independent hooks may still write shared config successfully.
        return None, False


def _perform_install(
    args: argparse.Namespace,
    *,
    token: str,
    clients: list[str],
    hook: bool | None,
    carried: list[str],
    record_sessions: bool | None,
    preview: InstallPreview | None = None,
    deferred_prunes: list[Callable[[], None]] | None = None,
) -> tuple[set[str], set[str]]:
    blocked: set[str] = getattr(args, "_blocked_mcp", set())
    mcp_paths: dict[str, Path] = getattr(args, "_mcp_paths", {})
    active = [client for client in clients if client not in blocked]
    mcp_failed: set[str] = set(clients) & blocked
    if active and (
        getattr(args, "shunt_max_lines", None) is not None
        or getattr(args, "shunt_read_cap", None) is not None
    ):
        if not write_loom_config(
            label="code hook",
            dry_run=args.dry_run,
            preview=preview,
            shunt_max_lines=args.shunt_max_lines,
            shunt_read_cap=args.shunt_read_cap,
        ):
            return set(clients), set()
    for client in active:
        try:
            ok = _install_one(
                client,
                server_url=args.server_url,
                token=token,
                name=args.name,
                dry_run=args.dry_run,
                toolset=args.toolset,
                schema_profile=getattr(args, "schema_profile", ""),
                force=bool(getattr(args, "force", False)),
                preview=preview,
                planned_path=mcp_paths.get(client),
            )
        except (OSError, ValueError) as exc:
            print(
                f"ERROR ({client}): could not install ({redact_text(str(exc), (token,))})",
                file=sys.stderr,
            )
            ok = False
        if not ok:
            mcp_failed.add(client)
    # Claude Code also has a capture *plugin* (conversation hooks); wire its env
    # (LOOM_BASE_URL + LOOM_API_KEY) so background recording works, not just the tools.
    capture_failed: set[str] = set()
    if "claude-code" in active:
        try:
            captured = _install_claude_code_capture(
                args.server_url,
                token,
                dry_run=args.dry_run,
                record_sessions=record_sessions,
                preview=preview,
                name=args.name,
                mcp_failed="claude-code" in mcp_failed,
            )
        except (OSError, ValueError) as exc:
            print(
                f"ERROR (claude-code capture): {redact_text(str(exc), (token,))}", file=sys.stderr
            )
            captured = False
        if not captured:
            capture_failed.add("claude-code")
    chosen = getattr(args, "_chosen_clients", None)
    if chosen is None:
        chosen = install_hooks.chosen_clients(
            clients, named=bool(args.client), hook=hook, dry_run=args.dry_run, carried=carried
        )
    chosen = [client for client in chosen if client in active]
    # Cursor's capture is an entry in its hooks.json, which only a run that installs its
    # hook writes or removes; on Windows neither installs.
    if (
        record_sessions is not None
        and "cursor" in active
        and "cursor" not in chosen
        and sys.platform != "win32"
        and record_sessions != install_hooks.cursor_capture_installed()
    ):
        print(install_hooks.cursor_capture_line(record_sessions, carried))
    # Codex's capture, and Cursor's when its hooks are installed, take one answer a run.
    sessions = RecordSessions(
        record_sessions,
        [c for c in active if c != "cursor" or c in chosen],
        allow_prompt=not getattr(args, "_recording_decided", False),
        answers=getattr(args, "_record_sessions_answers", None),
    )
    # Codex's capture plugin reads ~/.loom/config.json, as the code hook does: a run writes
    # the file once.
    config, capture_ok = _capture_codex(args, token, active, sessions, preview)
    hook_failed = set(
        install_hooks.install_hooks(
            active,
            chosen,
            server_url=args.server_url,
            token=token,
            dry_run=args.dry_run,
            record_sessions=sessions,
            config=config,
            name=args.name,
            preview=preview,
            deferred_prunes=deferred_prunes,
        )
    )
    if not capture_ok:
        capture_failed.add("codex")
    return mcp_failed, hook_failed | capture_failed


def _cmd_install_diff(args: argparse.Namespace) -> int:
    """`loom install --diff`: the redacted unified diff a real run would write."""
    if agent_mode():
        print(
            "ERROR: not installing in agent mode: the plugin's hooks exchange this agent's "
            "workload token themselves, and an installed token would replace it. To install "
            "a person's token, unset LOOM_CLIENT_ID first.",
            file=sys.stderr,
        )
        return 2
    hook = getattr(args, "hook", None)
    waiting = [
        c
        for c in args.client or ()
        if c in HOOK_INSTALL_CLIENTS and not HOOK_CLIENTS[c].allow_verified
    ]
    if hook and waiting:
        for client in waiting:
            print(f"ERROR: {install_hooks.not_verified_line(client)}", file=sys.stderr)
        return 2
    token, _ = resolve_token(args.token)
    if not token and (why := _needs_token(args.server_url)):
        print(
            f"ERROR: {why} (or set LOOM_API_KEY, or save one to ~/.loom/token). "
            "Use `loom mint-token --subject you@example.com --org default "
            "--namespaces my-ns --roles writer` to generate one.",
            file=sys.stderr,
        )
        return 2
    if not token:
        print(
            f"{server_shown(args.server_url)} runs without sign-in: installing with no token. "
            "The MCP tools work; the code hook and the capture plugins do nothing until a "
            "token is saved."
        )
    carried = _carried(args, token)
    clients = list(args.client) if args.client else _detect_installed_clients()
    if not clients:
        print(
            "No supported AI clients detected (looked for: "
            + ", ".join(INSTALL_CLIENTS)
            + "). Pass --client <name> to wire one explicitly.",
            file=sys.stderr,
        )
        return 5
    args.dry_run = True
    args._chosen_clients = install_hooks.chosen_clients(
        clients, named=bool(args.client), hook=hook, dry_run=True, carried=carried
    )
    mcp_paths = {client: resolve_install_path(client) for client in clients}
    if not _check_install_conflicts(
        args, token=token, clients=clients, mcp_paths=mcp_paths, hook=hook, carried=carried
    ):
        return 1
    preview, mcp_failed, hook_failed, errors = args._install_plan
    from server.cli.install_diff import render_preview

    if errors:
        print(redact_text(errors, (token,)), end="", file=sys.stderr)
    print(render_preview(preview, secrets=(token,)), end="")
    if mcp_failed or hook_failed:
        failed = sorted(mcp_failed | hook_failed)
        print(
            f"installed: {', '.join(c for c in clients if c not in failed)}; "
            f"failed: {', '.join(c for c in clients if c in failed)}",
            file=sys.stderr,
        )
        return 1
    return 0


def _install_summary(
    clients: list[str],
    mcp_failed: set[str],
    hook_failed: set[str],
    *,
    server_url: str,
    dry_run: bool,
) -> int:
    """The closing lines: the restart reminder when a client's MCP entry was written, even
    with its code hook failed, and `installed: …; failed: …` with exit 1 when a client's
    MCP entry or code hook failed."""
    if not dry_run and len(mcp_failed) < len(clients):
        shown = server_shown(server_url)
        print(f"\nRestart the affected client(s) to load Loom (server: {shown}/mcp).")
    failed = mcp_failed | hook_failed
    if not failed:
        return 0
    installed = [c for c in clients if c not in failed]
    print(
        f"\ninstalled: {', '.join(installed) or 'none'}; "
        f"failed: {', '.join(c for c in clients if c in failed)}",
        file=sys.stderr,
    )
    return 1


def render_install_preview(preview: InstallPreview) -> str:
    """Render a preview with local credentials masked; never expose the looked-up token."""
    from server.cli.install_diff import render_preview

    try:
        secret = found_token(None)[0] or ""
    except Exception:  # noqa: BLE001 — previews still redact structured secrets if lookup fails
        secret = ""
    return render_preview(preview, secrets=(secret,))


def _cmd_remove(args: argparse.Namespace) -> int:
    """`loom install --remove`: the `loom uninstall` alias."""
    if not getattr(args, "client", None) and not getattr(args, "all", False):
        print("ERROR: --remove needs --client or --all", file=sys.stderr)
        return 2
    from server.cli.uninstall import uninstall

    name = getattr(args, "name", None)
    return uninstall(
        clients=getattr(args, "client", None),
        all_clients=bool(getattr(args, "all", False)),
        name=name,
        dry_run=bool(args.dry_run),
        diff=bool(getattr(args, "diff", False)),
        force=bool(getattr(args, "force", False)),
        purge_config=bool(getattr(args, "purge_config", False)),
    )
