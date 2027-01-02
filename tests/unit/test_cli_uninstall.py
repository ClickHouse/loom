"""Install receipts, redacted diffs and receipt-driven uninstall."""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

import server.cli.install as cli
import server.cli.install_hooks as hooks
from server.cli.uninstall import add_parser as add_uninstall_parser

FAKE_NODE = """#!/usr/bin/env bash
case "$1" in
  --version) echo v20.0.0 ;;
  --input-type=module) printf '%s' '{}' ;;
  *) cat >/dev/null; printf '%s\\n' '{}' ;;
esac
"""


def _token(namespaces: list[str]) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"namespaces": namespaces}).encode())
    return "e30." + claims.decode().rstrip("=") + ".sig"


TOKEN = _token(["team-a"])
SECRET = TOKEN


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(
        "server.cli.install_lock.receipt_lock_path", lambda: tmp_path / "install.lock"
    )
    for name in (
        "XDG_CONFIG_HOME",
        "OPENCODE_CONFIG_DIR",
        "CODEX_HOME",
        "COPILOT_HOME",
        "CLAUDE_CONFIG_DIR",
        "LOOM_API_KEY",
        "LOOM_CLIENT_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    node = tmp_path / "bin" / "node"
    node.parent.mkdir()
    node.write_text(FAKE_NODE)
    node.chmod(0o755)
    loom = tmp_path / "bin" / "loom"
    loom.write_text("#!/bin/sh\n")
    loom.chmod(0o755)
    found = {"node": str(node), "loom": str(loom)}
    monkeypatch.setattr(shutil, "which", lambda name: found.get(name))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    return home


def _parsed(
    argv: list[str], token: str = TOKEN, server_url: str = "https://loom.test"
) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cli._add_install_flags(parser)
    return parser.parse_args([*argv, "--token", token, "--server-url", server_url])


def _install(*argv: str, token: str = TOKEN, server_url: str = "https://loom.test") -> int:
    return cli._cmd_install(_parsed(list(argv), token=token, server_url=server_url))


def _uninstall(*argv: str) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    add_uninstall_parser(sub)
    args = parser.parse_args(["uninstall", *argv])
    return args.func(args)


def _snapshot(home: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(home)): p.read_bytes()
        for p in sorted(home.rglob("*"))
        if p.is_file() and ".loom/code-hook" not in str(p)
    }


def test_install_receipt_is_private_secret_free_and_stable_on_rerun(home: Path) -> None:
    assert _install("--client", "zed", "gemini", "--no-hook", "--no-record-sessions") == 0
    receipt_path = home / ".loom" / "install-receipt.json"
    assert receipt_path.is_file()
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    text = receipt_path.read_text()
    assert SECRET not in text
    receipt = json.loads(text)
    assert receipt["version"] == 1
    assert set(receipt["installs"]) == {"zed", "gemini"}
    assert all(
        change["kind"] == "mcp_entry"
        for entry in receipt["installs"].values()
        for change in entry["changes"]
    )
    first = receipt["installs"]["zed"]
    assert first["installed_at"]
    assert first["changes"][0]["file_created"] is True

    assert (
        _install("--client", "zed", "--no-hook", "--no-record-sessions", token="ANOTHER-SECRET")
        == 0
    )
    second = json.loads(receipt_path.read_text())["installs"]["zed"]
    assert "ANOTHER-SECRET" not in receipt_path.read_text()
    assert second["installed_at"] == first["installed_at"]
    assert second["changes"][0]["file_created"] is True


def test_install_diff_redacts_and_writes_nothing(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zed = home / ".config" / "zed" / "settings.json"
    zed.parent.mkdir(parents=True)
    original = '// mine\n{"theme": "dark", "context_servers": {"other": {"url": "https://o"}}}\n'
    zed.write_text(original)
    cursor = home / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "user": {
                        "url": "https://x",
                        "headers": {"Authorization": "Bearer OTHER-SECRET"},
                    }
                }
            },
            indent=2,
        )
        + "\n",
    )
    before = _snapshot(home)
    rc = _install(
        "--client",
        "cursor",
        "zed",
        "--no-hook",
        "--no-record-sessions",
        "--diff",
        server_url="https://robot:s3cret@loom.test",
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "--- " in out and "+++ " in out
    assert SECRET not in out
    assert "OTHER-SECRET" not in out
    assert "robot" not in out and "s3cret" not in out
    assert '"X-Loom-Client": "<redacted>"' in out
    assert "<redacted>" in out
    assert "// mine" in out
    assert _snapshot(home) == before
    assert not (home / ".loom").exists()


def test_no_hook_install_and_uninstall_round_trip(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cursor = home / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(json.dumps({"mcpServers": {"user": {"url": "https://x"}}}, indent=2) + "\n")
    zed = home / ".config" / "zed" / "settings.json"
    zed.parent.mkdir(parents=True)
    zed.write_text('{\n  // keep this\n  "theme": "dark"\n}\n')
    (home / ".loom").mkdir()
    (home / ".loom" / "token").write_text("SAVED-TOKEN\n")
    (home / ".loom" / "config.json").write_text("{}")
    pristine = _snapshot(home)

    assert (
        _install(
            "--client", "cursor", "zed", "opencode", "gemini", "--no-hook", "--no-record-sessions"
        )
        == 0
    )
    assert SECRET not in (home / ".loom" / "install-receipt.json").read_text()
    capsys.readouterr()

    assert _uninstall("--all", "--diff") == 0
    out = capsys.readouterr().out
    assert SECRET not in out
    assert "<redacted>" in out
    assert "--- " in out
    assert (home / ".loom" / "install-receipt.json").is_file()

    assert _uninstall("--all") == 0
    capsys.readouterr()
    assert (home / ".loom" / "token").read_text() == "SAVED-TOKEN\n"
    assert cursor.read_text() == pristine[".cursor/mcp.json"].decode()
    assert zed.read_text() == pristine[".config/zed/settings.json"].decode()
    assert not (home / ".config" / "opencode" / "opencode.json").exists()
    assert not (home / ".gemini" / "settings.json").exists()
    # No hook or capture wrote this user-owned file.
    assert (home / ".loom" / "config.json").read_bytes() == pristine[".loom/config.json"]
    assert not (home / ".loom" / "install-receipt.json").exists()
    before_again = _snapshot(home)
    assert _uninstall("--all") == 0
    assert _snapshot(home) == before_again


def test_uninstall_reports_drift_and_force_removes(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _install("--client", "cursor", "zed", "--no-hook", "--no-record-sessions") == 0
    cursor = home / ".cursor" / "mcp.json"
    doc = json.loads(cursor.read_text())
    doc["mcpServers"]["loom"]["url"] = "https://changed"
    cursor.write_text(json.dumps(doc, indent=2) + "\n")
    capsys.readouterr()

    assert _uninstall("--client", "cursor") == 1
    captured = capsys.readouterr()
    assert "changed since install" in captured.err
    assert json.loads(cursor.read_text())["mcpServers"]["loom"]["url"] == "https://changed"
    receipt = json.loads((home / ".loom" / "install-receipt.json").read_text())
    assert "cursor" in receipt["installs"] and "zed" in receipt["installs"]

    assert _uninstall("--client", "cursor", "--force") == 0
    capsys.readouterr()
    assert not cursor.exists() or "loom" not in json.loads(cursor.read_text()).get("mcpServers", {})
    receipt = json.loads((home / ".loom" / "install-receipt.json").read_text())
    assert "cursor" not in receipt["installs"] and "zed" in receipt["installs"]


def test_uninstall_malformed_client_leaves_it_and_removes_the_rest(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _install("--client", "gemini", "zed", "--no-hook") == 0
    gemini = home / ".gemini" / "settings.json"
    gemini.write_bytes(b'{"mcpServers": "\xff"}')
    before = gemini.read_bytes()
    capsys.readouterr()
    assert _uninstall("--all") == 1
    captured = capsys.readouterr()
    assert "ERROR (gemini):" in captured.err
    assert gemini.read_bytes() == before
    assert not (home / ".config" / "zed" / "settings.json").exists()
    receipt = json.loads((home / ".loom" / "install-receipt.json").read_text())
    assert set(receipt["installs"]) == {"gemini"}


def test_purge_config_preserves_user_keys_and_token(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".loom").mkdir()
    (home / ".loom" / "token").write_text("SAVED\n")
    (home / ".loom" / "config.json").write_text(json.dumps({"mine": 1}))
    assert _install("--client", "cursor", "--record-sessions") == 0
    wrapper = (
        home / ".loom" / "code-hook" / hooks.bundle_version() / "cursor" / "loom-session-hook.sh"
    )
    assert wrapper.is_file()
    config = home / ".loom" / "config.json"
    assert json.loads(config.read_text())["mine"] == 1
    capsys.readouterr()
    assert _uninstall("--client", "cursor") == 0
    assert "✓ config: removed Loom keys from ~/.loom/config.json" in capsys.readouterr().out
    assert json.loads(config.read_text()) == {"mine": 1}
    assert (home / ".loom" / "token").read_text() == "SAVED\n"
    assert not wrapper.exists()


def test_removing_one_hook_client_keeps_the_shared_capture_wrapper(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _install("--client", "cursor", "gemini", "--record-sessions") == 0
    wrapper = (
        home / ".loom" / "code-hook" / hooks.bundle_version() / "cursor" / "loom-session-hook.sh"
    )
    assert wrapper.is_file()
    capsys.readouterr()
    assert _uninstall("--client", "gemini") == 0
    capsys.readouterr()
    assert wrapper.is_file()
    session_end = json.loads((home / ".cursor" / "hooks.json").read_text())["hooks"]["sessionEnd"]
    assert any(str(wrapper) in entry["command"] for entry in session_end)
    assert not (home / ".gemini" / "settings.json").exists()
    assert _uninstall("--client", "cursor") == 0
    assert not wrapper.exists()
    assert not (home / ".loom" / "config.json").exists()


def _fake_binary(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / "bin" / name
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


CLAUDE_FAKE = """
import json, os, pathlib, sys
home = pathlib.Path(os.environ["HOME"])
configured = os.environ.get("CLAUDE_CONFIG_DIR")
path = pathlib.Path(configured) / ".claude.json" if configured else home / ".claude.json"
path.parent.mkdir(parents=True, exist_ok=True)
doc = json.loads(path.read_text()) if path.exists() else {}
servers = doc.setdefault("mcpServers", {})
args = sys.argv[1:]
if args[:2] == ["mcp", "add"]:
    name, url = args[4], args[5]
    servers[name] = {"type": "http", "url": url, "headers": {"Authorization": "Bearer ${LOOM_API_KEY}"}}
elif args[:2] == ["mcp", "remove"]:
    servers.pop(args[2], None)
with open(os.environ["FAKE_CLI_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
path.write_text(json.dumps(doc, indent=2) + "\\n")
"""

CODEX_FAKE = """
import os, pathlib, sys
home = pathlib.Path(os.environ.get("CODEX_HOME") or pathlib.Path(os.environ["HOME"]) / ".codex")
path = home / "config.toml"
args = sys.argv[1:]
text = path.read_text() if path.exists() else ""
if args[:2] == ["mcp", "add"]:
    name, url = args[2], args[args.index("--url") + 1]
    text += f'[mcp_servers.{name}]\\nurl = "{url}"\\nbearer_token_env_var = "LOOM_API_KEY"\\n'
elif args[:2] == ["mcp", "remove"]:
    name = args[2]
    lines = text.splitlines(keepends=True)
    kept, skipping = [], False
    for line in lines:
        if line.startswith("["):
            skipping = line.startswith(f"[mcp_servers.{name}]") or line.startswith(f"[mcp_servers.{name}.")
        if not skipping:
            kept.append(line)
    text = "".join(kept)
with open(os.environ["FAKE_CLI_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(text)
"""


def _cli_home(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    claude = _fake_binary(tmp_path, "claude", CLAUDE_FAKE)
    codex = _fake_binary(tmp_path, "codex", CODEX_FAKE)
    log = tmp_path / "cli.log"
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ.get('PATH', '')}")
    found = {
        "node": shutil.which("node"),
        "loom": shutil.which("loom"),
        "claude": str(claude),
        "codex": str(codex),
    }
    monkeypatch.setattr(shutil, "which", lambda name: found.get(name))
    return claude, codex, log


def test_cli_managed_clients_install_and_uninstall(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "claude-code", "codex", "--no-record-sessions") == 0
    receipt = json.loads((home / ".loom" / "install-receipt.json").read_text())
    assert SECRET not in json.dumps(receipt)
    assert "claude-code" in receipt["installs"] and "codex" in receipt["installs"]
    assert any(
        c["kind"] == "cli_server" and c["cli"] == "claude"
        for c in receipt["installs"]["claude-code"]["changes"]
    )
    assert any(
        c["kind"] == "cli_server" and c["cli"] == "codex"
        for c in receipt["installs"]["codex"]["changes"]
    )
    assert (home / ".claude.json").is_file() and (home / ".codex" / "config.toml").is_file()
    capsys.readouterr()

    calls_before = log.read_text()
    assert _uninstall("--all", "--diff") == 0
    out = capsys.readouterr().out
    assert SECRET not in out
    assert "would run: claude mcp remove loom -s user" in out
    assert "would run: codex mcp remove loom" in out
    assert log.read_text() == calls_before

    assert _uninstall("--all") == 0
    calls = log.read_text().splitlines()
    assert "mcp remove loom -s user" in calls
    assert "mcp remove loom" in calls
    assert not (home / ".claude.json").exists()
    assert not (home / ".codex" / "config.toml").exists()
    assert not (home / ".loom" / "install-receipt.json").exists()


def test_cli_managed_clients_fall_back_to_direct_edits(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "claude-code", "codex", "--no-record-sessions") == 0
    monkeypatch.setattr(
        shutil, "which", lambda name: {"node": "/bin/node", "loom": "/bin/loom"}.get(name)
    )
    assert _uninstall("--all") == 0
    assert not (home / ".claude.json").exists()
    assert not (home / ".codex" / "config.toml").exists()
    assert not (home / ".loom" / "install-receipt.json").exists()


def test_install_remove_alias_uses_the_receipt(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _install("--client", "cursor", "zed", "--no-hook", "--no-record-sessions") == 0
    parser = argparse.ArgumentParser()
    cli._add_install_flags(parser)
    assert cli._cmd_install(parser.parse_args(["--remove", "--client", "zed"])) == 0
    receipt = json.loads((home / ".loom" / "install-receipt.json").read_text())
    assert set(receipt["installs"]) == {"cursor"}
    assert cli._cmd_install(parser.parse_args(["--remove", "--all"])) == 0
    assert not (home / ".loom" / "install-receipt.json").exists()


@pytest.mark.parametrize(
    "text, secrets",
    [
        (
            '// note\n{"headers": {"X-Custom": "private-header", "Cookie": "private-cookie"}}',
            ("private-header", "private-cookie"),
        ),
        ('[mcp_servers.other.http_headers]\n"X-Custom" = "private-header"\n', ("private-header",)),
        (
            "[mcp_servers.other.http_headers]\n'X-Custom' = '''first-private\nsecond-private'''\n",
            ("first-private", "second-private"),
        ),
        (
            '[mcp_servers.other]\nhttp_headers = { "X-Custom" = "private-header" }\n',
            ("private-header",),
        ),
        ('"password" = "private-password"\n', ("private-password",)),
    ],
)
def test_preview_redacts_arbitrary_headers_and_quoted_toml(
    text: str, secrets: tuple[str, ...]
) -> None:
    from server.cli.install_diff import redact_text

    rendered = redact_text(text)
    assert "<redacted>" in rendered
    assert all(secret not in rendered for secret in secrets)


@pytest.mark.parametrize(
    "scheme",
    [
        "http",
        "https",
        "HTTP",
        "postgres",
        "postgresql",
        "mysql",
        "mongodb",
        "mongodb+srv",
        "redis",
        "rediss",
        "amqp",
        "git+ssh",
        "custom-v1.2",
    ],
)
@pytest.mark.parametrize("host", ["localhost:5432", "[2001:db8::1]:5432"])
@pytest.mark.parametrize(
    "userinfo",
    [
        "alice:private-password",
        "alice:p%40ss%2Fword%3F%23",
        ":private-password",
        "al'ice:pri'vate-password",
        "alice:p!$&'()*+,;=ss",
        "alice",
    ],
)
def test_connection_url_credentials_are_redacted_on_both_diff_sides(
    scheme: str, host: str, userinfo: str
) -> None:
    from server.cli.install_diff import redact_text, unified_diff

    url = f"{scheme}://{userinfo}@{host}/db"
    changed_url = f"{scheme}://{userinfo}@{host}/other"
    masked = f"{scheme}://<redacted>@{host}"
    assert redact_text(url) == masked + "/db"
    before = json.dumps({"args": [url]})
    after = json.dumps({"args": [changed_url]})
    rendered = unified_diff(Path("client.json"), before, after)
    assert userinfo not in rendered
    assert "-" + json.dumps({"args": [masked + "/db"]}) in rendered
    assert "+" + json.dumps({"args": [masked + "/other"]}) in rendered


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost/path",
        "https://[2001:db8::1]:8443/path",
        "postgresql://localhost/db",
        "mysql://[2001:db8::1]:3306/db",
        "mongodb+srv://cluster.example/db",
        "redis://localhost:6379/0",
        "custom-v1.2://localhost/path",
        "https://localhost/path/alice@example.com",
        "postgresql://localhost/db?owner=alice@example.com",
        "mysql://localhost/db#alice@example.com",
    ],
)
def test_connection_urls_without_userinfo_are_preserved(url: str) -> None:
    from server.cli.install_diff import redact_text

    assert redact_text(url) == url
    text = json.dumps({"args": [url]})
    assert redact_text(text) == text


_SERIALIZED_URI_CASES = [
    (
        r"postgresql:\/\/alice:private-password@localhost/db",
        r"postgresql:\/\/<redacted>@localhost/db",
    ),
    (
        "postgresql://al'ice:pri'vate-password@localhost/db",
        "postgresql://<redacted>@localhost/db",
    ),
    (
        r"https:\/\/al'ice:pri'vate-password@[2001:db8::1]:443/path",
        r"https:\/\/<redacted>@[2001:db8::1]:443/path",
    ),
    (
        r"mysql:\/\/alice:p%40ss%2Fword@[2001:db8::1]:3306/db",
        r"mysql:\/\/<redacted>@[2001:db8::1]:3306/db",
    ),
    (
        r"mongodb+srv:\u002f\/al\u0027ice:pri\u0027vate-password\u0040cluster.example/db",
        r"mongodb+srv:\u002f\/<redacted>\u0040cluster.example/db",
    ),
    (
        r"p\u006fstgresql\u003a\/\u002falice\u003aprivate-password\u0040localhost\u002fdb",
        r"p\u006fstgresql\u003a\/\u002f<redacted>\u0040localhost\u002fdb",
    ),
    (
        r"http:\/\u002falice:private\u002dpassword@localhost/path",
        r"http:\/\u002f<redacted>@localhost/path",
    ),
    (
        r"\ud83d\udd12 postgresql:\/\/alice:private-password@localhost/db",
        r"\ud83d\udd12 postgresql:\/\/<redacted>@localhost/db",
    ),
    (
        r"redis:\/\/:private-password@localhost/0 https://alice:other-password@localhost/path",
        r"redis:\/\/<redacted>@localhost/0 https://<redacted>@localhost/path",
    ),
]


@pytest.mark.parametrize("serialized,masked", _SERIALIZED_URI_CASES)
def test_serialized_uri_credentials_are_absent_from_both_diff_sides(
    serialized: str, masked: str
) -> None:
    from server.cli.install_diff import redact_text, unified_diff

    before = '{"args" : ["' + serialized + '"], "mode": 1}\n'
    after = json.dumps({"args": [json.loads('"' + serialized + '"')], "mode": 2}) + "\n"
    expected_before = before.replace(serialized, masked)
    expected_after = json.dumps({"args": [json.loads('"' + masked + '"')], "mode": 2}) + "\n"
    assert redact_text(before) == expected_before
    assert redact_text(after) == expected_after
    for old, new, expected_old, expected_new in (
        (before, after, expected_before, expected_after),
        (after, before, expected_after, expected_before),
    ):
        rendered = unified_diff(Path("client.json"), old, new)
        assert "-" + expected_old.strip() in rendered
        assert "+" + expected_new.strip() in rendered
        for secret in (
            "alice",
            "al'ice",
            r"al\u0027ice",
            "private-password",
            r"private\u002dpassword",
            "pri'vate-password",
        ):
            assert secret not in rendered
        assert r"pri\u0027vate-password" not in rendered
        assert "p%40ss%2Fword" not in rendered
        assert "other-password" not in rendered


@pytest.mark.parametrize(
    "text",
    [
        r'{"args": ["postgresql:\/\/localhost/db?owner=alice@example.com"]}',
        r'{"args": ["https\u003a/\u002flocalhost/path#alice@example.com"]}',
        "args = ['https://localhost','alice@example.com']",
        'args = ["https://localhost", "alice@example.com"]',
    ],
)
def test_uri_redaction_preserves_credential_free_serialization(text: str) -> None:
    from server.cli.install_diff import redact_text

    assert redact_text(text) == text


@pytest.mark.parametrize("serialized,masked", _SERIALIZED_URI_CASES[:6])
def test_vscode_previews_redact_unrelated_connection_credentials(
    home: Path, capsys: pytest.CaptureFixture[str], serialized: str, masked: str
) -> None:
    path = cli.resolve_install_path("vscode")
    path.parent.mkdir(parents=True)
    url = json.loads('"' + serialized + '"')
    server = {"command": "postgres-mcp", "args": [url]}
    original = json.dumps({"servers": {"db": server}}, separators=(",", ":"))
    path.write_text(original.replace(json.dumps(url), '"' + serialized + '"'))
    before = _complete_snapshot(home)
    capsys.readouterr()

    assert _install("--client", "vscode", "--no-hook", "--diff") == 0
    output = capsys.readouterr()
    assert "password" not in output.out + output.err
    assert "p%40ss%2Fword" not in output.out + output.err
    assert masked in output.out
    assert f"--- {path}" in output.out
    assert _complete_snapshot(home) == before

    assert _install("--client", "vscode", "--no-hook") == 0
    assert json.loads(path.read_text())["servers"]["db"] == server
    path.write_text(path.read_text().replace(json.dumps(url), '"' + serialized + '"'))
    before = _complete_snapshot(home)
    capsys.readouterr()
    assert _uninstall("--client", "vscode", "--diff") == 0
    output = capsys.readouterr()
    assert "password" not in output.out + output.err
    assert "p%40ss%2Fword" not in output.out + output.err
    assert masked in output.out
    assert _complete_snapshot(home) == before


@pytest.mark.parametrize("client", ["claude", "codex"])
@pytest.mark.parametrize("serialized,masked", _SERIALIZED_URI_CASES)
def test_registration_diagnostics_redact_connection_credentials(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    client: str,
    serialized: str,
    masked: str,
) -> None:
    import subprocess

    url = json.loads('"' + serialized + '"')

    def fail(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 1, stdout=url + "\n", stderr='"' + serialized + '"\n'
        )

    monkeypatch.setattr(subprocess, "run", fail)
    assert cli._run_registration([client, "mcp", "add", "loom"], client) == 1
    output = capsys.readouterr()
    assert output.out == json.loads('"' + masked + '"') + "\n"
    assert output.err == '"' + masked + '"\n'
    for text in (output.out, output.err):
        assert "password" not in text and "p%40ss%2Fword" not in text
        assert "alice" not in text and "al'ice" not in text


def test_token_only_preview_still_shows_a_change() -> None:
    from server.cli.install_diff import unified_diff

    rendered = unified_diff(
        Path("config.json"), '{"token": "old-private"}', '{"token": "new-private"}'
    )
    assert "--- config.json" in rendered and "@@" in rendered
    assert "old-private" not in rendered and "new-private" not in rendered


def test_cli_receipt_does_not_store_credential_urls(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert (
        _install(
            "--client",
            "claude-code",
            "--no-record-sessions",
            server_url="https://user-private:pass-private@loom.test",
        )
        == 0
    )
    receipt = (home / ".loom/install-receipt.json").read_text()
    assert "user-private" not in receipt and "pass-private" not in receipt
    assert "command" not in json.loads(receipt)["installs"]["claude-code"]["changes"][0]


@pytest.mark.parametrize("client", list(cli.INSTALL_CLIENTS))
def test_all_clients_round_trip_with_custom_name(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    if client in ("claude-code", "codex"):
        _cli_home(home, tmp_path, monkeypatch)
    assert (
        _install("--client", client, "--name", "custom", "--no-hook", "--no-record-sessions") == 0
    )
    assert _uninstall("--client", client, "--name", "custom") == 0
    assert not (home / ".loom/install-receipt.json").exists()
    assert _uninstall("--client", client, "--name", "custom") == 0


@pytest.mark.parametrize("client", ["cursor", "gemini", "copilot", "opencode"])
def test_no_receipt_authorizes_no_removal(home: Path, client: str) -> None:
    assert _install("--client", client, "--no-record-sessions") == 0
    (home / ".loom/install-receipt.json").unlink()
    before = _snapshot(home)
    assert _uninstall("--client", client, "--force", "--purge-config") == 0
    assert _snapshot(home) == before


def test_identical_preexisting_entry_stays_user_owned(home: Path) -> None:
    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "loom": cli._install_entry(
                        "cursor",
                        "https://loom.test/mcp?toolset=coding&schema_profile=compact",
                        TOKEN,
                    )
                }
            },
            indent=2,
        )
        + "\n"
    )
    before = path.read_bytes()
    assert _install("--client", "cursor", "--no-hook", "--no-record-sessions") == 0
    assert _uninstall("--all") == 0
    assert path.read_bytes() == before


def test_untracked_shared_keys_survive_purge(home: Path) -> None:
    config = home / ".loom/config.json"
    config.parent.mkdir()
    config.write_text(
        json.dumps(
            {"url": "https://loom.test", "token": TOKEN, "record_sessions": False, "mine": 1}
        )
    )
    assert _install("--client", "cursor", "--no-record-sessions") == 0
    # url and token were already equal and remain user-owned; the install did not ask to change them.
    assert _uninstall("--all", "--purge-config") == 0
    doc = json.loads(config.read_text())
    assert doc["url"] == "https://loom.test" and doc["token"] == TOKEN and doc["mine"] == 1


def test_plugin_removal_keeps_unrelated_files(home: Path) -> None:
    assert _install("--client", "opencode", "--no-record-sessions") == 0
    plugin = hooks.hook_config("opencode")
    unrelated = plugin.with_name("mine.txt")
    unrelated.write_text("user-owned\n")
    bundle_file = home / ".loom/code-hook" / hooks.bundle_version() / "mine.txt"
    bundle_file.write_text("also user-owned\n")
    assert _uninstall("--all") == 0
    assert unrelated.read_text() == "user-owned\n"
    assert bundle_file.read_text() == "also user-owned\n"
    assert not plugin.exists()


def test_multiple_removal_previews_use_the_final_file_state(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.cli.uninstall as uninstall_cli

    assert _install("--client", "gemini", "--name", "one", "--no-record-sessions") == 0
    assert _install("--client", "gemini", "--name", "two", "--no-record-sessions") == 0
    planned = []
    monkeypatch.setattr(uninstall_cli, "_print_preview", planned.append)
    before = _snapshot(home)
    assert _uninstall("--all", "--diff") == 0
    assert _snapshot(home) == before
    changes = {change.path: change for change in planned[0].files}
    assert changes[home / ".gemini/settings.json"].after is None
    assert _uninstall("--all") == 0
    assert not (home / ".gemini/settings.json").exists()


def test_explicit_default_name_does_not_remove_custom_name(home: Path) -> None:
    assert _install("--client", "zed", "--no-hook") == 0
    assert _install("--client", "zed", "--name", "custom", "--no-hook") == 0
    assert _uninstall("--client", "zed", "--name", "loom") == 0
    servers = json.loads((home / ".config/zed/settings.json").read_text())["context_servers"]
    assert set(servers) == {"custom"}
    assert _uninstall("--all") == 0


def test_shared_config_fingerprints_follow_token_updates(home: Path) -> None:
    assert _install("--client", "cursor", "gemini", "--no-record-sessions") == 0
    assert (
        _install("--client", "cursor", "--no-record-sessions", token="another-private-token") == 0
    )
    assert _uninstall("--client", "cursor") == 0
    assert (home / ".loom/config.json").exists()
    assert _uninstall("--client", "gemini") == 0
    assert not (home / ".loom/config.json").exists()


def test_cli_zero_exit_without_registration_is_failure(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "zero-exit.log"
    monkeypatch.setenv("ZERO_EXIT_LOG", str(marker))
    binary = _fake_binary(
        tmp_path,
        "claude",
        (
            "import os, pathlib\n"
            "pathlib.Path(os.environ['ZERO_EXIT_LOG']).write_text('fake ran')\n"
            "raise SystemExit(0)\n"
        ),
    )
    monkeypatch.setenv("PATH", f"{binary.parent}:{os.environ.get('PATH', '')}")
    found = {"node": shutil.which("node"), "loom": shutil.which("loom"), "claude": str(binary)}
    monkeypatch.setattr(shutil, "which", found.get)
    assert _install("--client", "claude-code", "--no-record-sessions") == 1
    assert marker.read_text() == "fake ran"
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    assert all(c["kind"] != "cli_server" for c in receipt["installs"]["claude-code"]["changes"])


@pytest.mark.parametrize("client", ["zed", "opencode"])
def test_preexisting_jsonc_parent_sections_survive(home: Path, client: str) -> None:
    path = cli.resolve_install_path(client)
    path.parent.mkdir(parents=True)
    section = '"context_servers": {}' if client == "zed" else '"mcp": {"servers": {}}'
    path.write_text("{\n  // keep parent\n  " + section + "\n}\n")
    assert _install("--client", client, "--no-hook") == 0
    assert _uninstall("--all") == 0
    from server.cli.jsonc_edit import load_object

    expected = {"context_servers": {}} if client == "zed" else {"mcp": {"servers": {}}}
    assert load_object(path.read_text()) == expected
    assert "// keep parent" in path.read_text()


def test_quoted_toml_tables_and_multiline_strings_are_preserved() -> None:
    from server.cli.install_toml import remove_toml_table

    original = 'notes = """\n[mcp_servers.custom]\nkeep this\n"""\n'
    other = '\n# keep comment\n[mcp_servers.other]\nurl = "https://other"\n'
    text = original + '[mcp_servers."custom.name"]\nurl = "https://loom.test"\n' + other
    assert (
        remove_toml_table(text, ("mcp_servers", "custom.name"), include_children=True)
        == original + other
    )


def test_config_drift_keeps_receipt_for_retry(home: Path) -> None:
    assert _install("--client", "cursor", "--no-record-sessions") == 0
    config = home / ".loom/config.json"
    doc = json.loads(config.read_text())
    doc["token"] = "user-private-token"
    config.write_text(json.dumps(doc))
    assert _uninstall("--all") == 1
    assert json.loads(config.read_text())["token"] == "user-private-token"
    assert (home / ".loom/install-receipt.json").exists()
    assert _uninstall("--all", "--force") == 0
    assert not config.exists()


def test_unowned_credential_conflict_is_refused_before_writing(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {"mcpServers": {"loom": {"url": "https://original", "token": "original-private"}}}
        )
    )
    before = _snapshot(home)
    assert _install("--client", "cursor", "--no-hook") == 1
    assert _snapshot(home) == before
    captured = capsys.readouterr()
    assert "conflicting unowned entry" in captured.err
    assert "original-private" not in captured.out + captured.err
    assert not (home / ".loom/install-receipt.json").exists()


def test_receipt_replace_failure_keeps_the_existing_receipt(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli.install_receipt import empty_receipt, save_receipt

    path = save_receipt(empty_receipt())
    before = path.read_bytes()

    def refuse(source: str, target: Path) -> None:
        assert stat.S_IMODE(Path(source).stat().st_mode) == 0o600
        raise OSError("receipt replacement refused")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError, match="receipt replacement refused"):
        save_receipt({"version": 1, "installs": {"cursor": {}}})
    assert path.read_bytes() == before
    assert list(path.parent.glob("*.tmp")) == []


def test_install_diff_does_not_run_mutating_subprocesses(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    def read_only(argv, **kwargs):
        assert argv[1:] == ["--version"]
        return subprocess.CompletedProcess(argv, 0, stdout="v20.0.0\n")

    monkeypatch.setattr(subprocess, "run", read_only)
    before = _snapshot(home)
    assert _install("--client", "cursor", "--record-sessions", "--diff", "--dry-run") == 0
    rendered = capsys.readouterr().out
    assert "install-receipt.json" in rendered
    assert "code-hook.json" in rendered
    assert SECRET not in rendered
    assert _snapshot(home) == before


def test_install_partial_failure_records_the_successful_client(home: Path) -> None:
    path = home / ".gemini/settings.json"
    path.parent.mkdir()
    path.write_text("{broken")
    assert _install("--client", "gemini", "zed", "--no-hook") == 1
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    assert set(receipt["installs"]) == {"zed"}
    assert _uninstall("--all") == 0
    assert path.read_text() == "{broken"


def test_secret_change_remains_visible_beside_an_unrelated_change() -> None:
    from server.cli.install_diff import unified_diff

    before = json.dumps({"token": "old-private", "setting": 1}, indent=2)
    after = json.dumps({"token": "new-private", "setting": 2}, indent=2)
    rendered = unified_diff(Path("config.json"), before, after)
    assert '-  "token": "<redacted>"' in rendered
    assert '+  "token": "<redacted>"' in rendered
    assert "old-private" not in rendered and "new-private" not in rendered


def test_codex_preview_updates_an_existing_url(home: Path) -> None:
    from server.cli.install_diff import InstallPreview

    path = home / ".codex/config.toml"
    path.parent.mkdir()
    path.write_text('[mcp_servers.loom]\nurl = "https://old.test/mcp"\n')
    before = path.read_bytes()
    preview = InstallPreview()
    cli._preview_codex_config(preview, path, name="loom", mcp_url="https://new.test/mcp")
    assert 'url = "https://new.test/mcp"' in preview.files[0].after
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "text",
    [
        '{"http_headers": {"X-Custom": "demo-secret"}}',
        '{"headers": /* comment */ {"X-Custom": "demo-secret"}}',
        '{"headers": { /* } */ "X-Custom": "demo-secret"}}',
        '{"headers": { // }\n "X-Custom": "demo-secret"}, "theme": "dark"}',
        '{"heade\\u0072s": {"X-Custom": "demo-secret"}}',
    ],
)
def test_jsonc_header_redaction_skips_comments(text: str) -> None:
    from server.cli.install_diff import redact_text, unified_diff
    from server.cli.jsonc_edit import load_object

    redacted = redact_text(text)
    assert "demo-secret" not in redacted
    assert "<redacted>" in redacted
    assert load_object(redacted)
    assert "demo-secret" not in unified_diff(Path("client.jsonc"), text, text + "\n")


def test_untouched_hook_and_wrapper_drift_is_not_adopted(home: Path) -> None:
    assert _install("--client", "cursor", "--record-sessions") == 0
    receipt_path = home / ".loom/install-receipt.json"
    original = json.loads(receipt_path.read_text())
    tracked = {
        (c["kind"], c["path"], c.get("event"), c.get("role")): c["fingerprint"]
        for c in original["installs"]["cursor"]["changes"]
        if c["kind"] in ("hook_entry", "capture_wrapper")
    }
    hook_path = hooks.hook_config("cursor")
    doc = json.loads(hook_path.read_text())
    doc["hooks"]["sessionEnd"][0]["timeout"] = 999
    edited_hook = doc["hooks"]["sessionEnd"][0]
    hook_path.write_text(json.dumps(doc, indent=2) + "\n")
    wrapper = home / ".loom/code-hook" / hooks.bundle_version() / hooks._WRAPPER
    wrapper.write_text(wrapper.read_text() + "# user change\n")
    changed_wrapper = wrapper.read_bytes()

    assert _install("--client", "cursor", "--no-hook") == 0
    updated = json.loads(receipt_path.read_text())
    for change in updated["installs"]["cursor"]["changes"]:
        identity = (change["kind"], change["path"], change.get("event"), change.get("role"))
        if identity in tracked:
            assert change["fingerprint"] == tracked[identity]
    assert _uninstall("--all") == 1
    assert wrapper.read_bytes() == changed_wrapper
    # The edited code hook stays; the unchanged capture entry can be removed.
    assert json.loads(hook_path.read_text())["hooks"]["sessionEnd"] == [edited_hook]


@pytest.mark.parametrize("client", ["cursor", "claude-code", "codex"])
def test_shared_unowned_credentials_are_not_overwritten(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    if client == "claude-code":
        _cli_home(home, tmp_path, monkeypatch)
        path = cli.claude_settings_path()
        original = {"env": {"LOOM_API_KEY": "user-private", "LOOM_BASE_URL": "https://original"}}
    else:
        if client == "codex":
            _cli_home(home, tmp_path, monkeypatch)
        path = home / ".loom/config.json"
        original = {"token": "user-private", "url": "https://original"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(original))
    before = _snapshot(home)
    assert _install("--client", client, "--no-record-sessions", "--force") == 1
    assert _snapshot(home) == before
    assert not (home / ".loom/install-receipt.json").exists()


def test_owned_reinstall_and_token_rotation_remain_supported(home: Path) -> None:
    assert _install("--client", "cursor", "gemini", "--no-record-sessions") == 0
    assert _install("--client", "cursor", "--no-record-sessions") == 0
    assert _install("--client", "cursor", "--no-record-sessions", token="rotated-private") == 0
    receipt = (home / ".loom/install-receipt.json").read_text()
    assert "rotated-private" not in receipt
    assert _uninstall("--all") == 0


def test_directory_cleanup_preserves_preexisting_empty_directories(home: Path) -> None:
    plugin_parent = hooks.hook_config("opencode").parent
    bundle_parent = home / ".loom/code-hook" / hooks.bundle_version()
    plugin_parent.mkdir(parents=True)
    bundle_parent.mkdir(parents=True)
    assert _install("--client", "opencode", "--no-record-sessions") == 0
    assert _uninstall("--all") == 0
    assert plugin_parent.is_dir()
    assert bundle_parent.is_dir()
    assert not list(plugin_parent.iterdir())
    assert not list(bundle_parent.iterdir())


def test_directory_cleanup_removes_recorded_created_directories(home: Path) -> None:
    assert _install("--client", "opencode", "--no-record-sessions") == 0
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    created = {
        Path(directory)
        for entry in receipt["installs"].values()
        for change in entry["changes"]
        for directory in change.get("created_dirs", [])
    }
    assert hooks.hook_config("opencode").parent in created
    assert _uninstall("--all") == 0
    assert all(not directory.exists() for directory in created)


def test_untouched_drift_does_not_refresh_other_receipt_owners(home: Path) -> None:
    assert _install("--client", "gemini", "--name", "one", "--no-record-sessions") == 0
    assert _install("--client", "gemini", "--name", "two", "--no-record-sessions") == 0
    receipt_path = home / ".loom/install-receipt.json"
    original = json.loads(receipt_path.read_text())
    expected = {
        owner: {c["event"]: c["fingerprint"] for c in entry["changes"] if c["kind"] == "hook_entry"}
        for owner, entry in original["installs"].items()
    }
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    event = next(iter(expected["gemini/one"]))
    doc["hooks"][event][0]["timeout"] = 999
    path.write_text(json.dumps(doc))
    assert _install("--client", "gemini", "--name", "two", "--no-hook") == 0
    updated = json.loads(receipt_path.read_text())
    for owner, entry in updated["installs"].items():
        for change in entry["changes"]:
            if change["kind"] == "hook_entry":
                assert change["fingerprint"] == expected[owner][change["event"]]
    assert _uninstall("--all") == 1
    assert json.loads(path.read_text())["hooks"][event][0]["timeout"] == 999


def test_remove_alias_preserves_legacy_hook_installation_without_receipt(home: Path) -> None:
    assert _install("--client", "cursor", "--record-sessions") == 0
    (home / ".loom/install-receipt.json").unlink()
    before = _snapshot(home)
    parser = argparse.ArgumentParser()
    cli._add_install_flags(parser)
    assert cli._cmd_install(parser.parse_args(["--remove", "--client", "cursor"])) == 0
    assert _snapshot(home) == before
    assert hooks.hook_config("cursor").is_file()


def test_unpreviewable_cli_replacement_does_not_run_the_client(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.codex_config_path()
    path.parent.mkdir()
    path.write_text('[mcp_servers.loom]\ncommand = "user-command"\nargs = ["user-private"]\n')
    before = _snapshot(home)
    assert _install("--client", "codex", "--no-record-sessions") == 1
    assert _snapshot(home) == before
    assert not log.exists()


@pytest.mark.parametrize("client", ["zed", "opencode"])
def test_identical_preexisting_jsonc_entry_remains_user_owned(home: Path, client: str) -> None:
    from server.identity.app.token_clients import config_path_keys

    path = cli.resolve_install_path(client)
    path.parent.mkdir(parents=True)
    url = "https://loom.test/mcp" + (
        "?toolset=coding&schema_profile=compact" if client == "opencode" else ""
    )
    document = {"loom": cli._install_entry(client, url, TOKEN)}
    for section in reversed(config_path_keys(client)):
        document = {section: document}
    original = "// User-owned server\n" + json.dumps(document, indent=2) + "\n"
    path.write_text(original)

    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 0
    assert not (home / ".loom/install-receipt.json").exists()
    assert _uninstall("--all") == 0
    assert path.read_text() == original


@pytest.mark.parametrize("client", ["zed", "opencode"])
def test_conflicting_preexisting_jsonc_entry_is_refused_without_mutation(
    home: Path, client: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.identity.app.token_clients import config_path_keys

    path = cli.resolve_install_path(client)
    path.parent.mkdir(parents=True)
    document = {"loom": cli._install_entry(client, "https://original.test/mcp", "user-private")}
    for section in reversed(config_path_keys(client)):
        document = {section: document}
    path.write_text("/* User-owned credentials */\n" + json.dumps(document, indent=2) + "\n")
    before = _snapshot(home)

    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 1
    assert _snapshot(home) == before
    captured = capsys.readouterr()
    assert "conflicting unowned entry" in captured.err
    assert "user-private" not in captured.out + captured.err
    assert not (home / ".loom/install-receipt.json").exists()


def test_uninstall_uses_the_receipt_codex_profile(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    recorded = home / "recorded-codex"
    unrelated = home / "unrelated-codex"
    monkeypatch.setenv("CODEX_HOME", str(recorded))
    assert _install("--client", "codex", "--no-record-sessions") == 0
    unrelated.mkdir()
    other = unrelated / "config.toml"
    other.write_text('[mcp_servers.loom]\nurl = "https://other.test/mcp"\n')
    before = other.read_bytes()
    monkeypatch.setenv("CODEX_HOME", str(unrelated))

    assert _uninstall("--client", "codex") == 0
    assert other.read_bytes() == before
    assert not (recorded / "config.toml").exists()
    assert "mcp remove loom" in log.read_text().splitlines()


@pytest.mark.parametrize("force", [False, True])
def test_gemini_removal_preserves_user_commands_in_a_managed_group(home: Path, force: bool) -> None:
    assert _install("--client", "gemini", "--no-record-sessions") == 0
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    group = doc["hooks"]["BeforeTool"][0]
    mine = {"type": "command", "name": "user-hook", "command": "echo mine"}
    group["hooks"].append(mine)
    if force:
        group["user_setting"] = "keep"
        group["hooks"][0]["timeout"] = 999
    path.write_text(json.dumps(doc, indent=2) + "\n")

    assert _uninstall("--all", *(["--force"] if force else [])) == 0
    remaining = json.loads(path.read_text())["hooks"]["BeforeTool"][0]
    assert remaining == {**group, "hooks": [mine]}


@pytest.mark.parametrize("preview", [False, True])
def test_unowned_opencode_plugin_conflict_is_refused_before_writes(
    home: Path, preview: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    path = hooks.hook_config("opencode")
    path.parent.mkdir(parents=True)
    original = b"// user plugin\nexport default () => ({ mine: true });\n"
    path.write_bytes(original)
    before = _snapshot(home)
    assert (
        _install("--client", "opencode", "--no-record-sessions", *(["--diff"] if preview else []))
        == 1
    )
    assert path.read_bytes() == original
    assert _snapshot(home) == before
    assert "conflicting unowned plugin file" in capsys.readouterr().err


@pytest.mark.parametrize("client", ["cursor", "gemini", "opencode", "vscode", "zed"])
def test_uninstall_preserves_user_added_version_in_mcp_config(home: Path, client: str) -> None:
    from server.cli.jsonc_edit import load_object

    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 0
    path = cli.resolve_install_path(client)
    doc = load_object(path.read_text())
    doc["version"] = 1
    path.write_text(json.dumps(doc, indent=2) + "\n")
    assert _uninstall("--all") == 0
    assert load_object(path.read_text()) == {"version": 1}


@pytest.mark.parametrize("client", ["cursor", "copilot"])
def test_uninstall_preserves_preexisting_hook_version(home: Path, client: str) -> None:
    path = hooks.hook_config(client)
    path.parent.mkdir(parents=True)
    path.write_text('{"version": 1}\n')
    assert _install("--client", client, "--no-record-sessions") == 0
    assert _uninstall("--all") == 0
    assert json.loads(path.read_text()) == {"version": 1}


def test_codex_inline_tools_are_validated_before_cli_invocation(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.codex_config_path()
    path.parent.mkdir()
    path.write_text(
        '[mcp_servers.loom]\nurl = "https://loom.test/mcp?toolset=coding"\ntools = {}\n'
    )
    before = _snapshot(home)
    assert _install("--client", "codex", "--no-record-sessions") == 1
    assert _snapshot(home) == before
    assert not log.exists()


def test_printed_default_removal_preserves_custom_server(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import shlex

    assert _install("--client", "cursor", "--no-record-sessions") == 0
    out = capsys.readouterr().out
    removal = next(
        line.strip().removeprefix("Remove: ")
        for line in out.splitlines()
        if line.strip().startswith("Remove: ")
    )
    assert "--name loom" in removal
    assert _install("--client", "cursor", "--name", "custom", "--no-record-sessions") == 0
    parser = argparse.ArgumentParser()
    cli._add_install_flags(parser)
    assert cli._cmd_install(parser.parse_args(shlex.split(removal)[2:])) == 0
    servers = json.loads(cli.resolve_install_path("cursor").read_text())["mcpServers"]
    assert set(servers) == {"custom"}


def test_shared_config_ownership_survives_codex_then_vscode_removal(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "codex", "vscode", "--no-hook", "--no-record-sessions") == 0
    config = home / ".loom/config.json"
    before = config.read_bytes()
    assert _uninstall("--client", "codex") == 0
    assert config.read_bytes() == before
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    assert set(receipt["installs"]) == {"vscode"}
    assert any(
        change["kind"] == "config_key" for change in receipt["installs"]["vscode"]["changes"]
    )
    assert _uninstall("--client", "vscode") == 0
    assert not config.exists()


def test_claude_profile_install_and_removal_leave_default_profile_untouched(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    default = home / ".claude.json"
    default.write_text('{"mcpServers": {"loom": {"url": "https://other.test"}}}\n')
    before = default.read_bytes()
    profile = home / "claude-profile"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    assert _install("--client", "claude-code", "--no-record-sessions") == 0
    assert (profile / ".claude.json").exists()
    assert (profile / "settings.json").exists()
    assert default.read_bytes() == before
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert _uninstall("--client", "claude-code") == 0
    assert default.read_bytes() == before
    assert not (profile / ".claude.json").exists()
    assert "mcp remove loom -s user" in log.read_text().splitlines()


def test_install_diff_includes_capture_wrapper_deletion(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _install("--client", "cursor", "--record-sessions") == 0
    wrapper = home / ".loom/code-hook" / hooks.bundle_version() / hooks._WRAPPER
    before = wrapper.read_bytes()
    capsys.readouterr()
    assert _install("--client", "cursor", "--no-record-sessions", "--diff") == 0
    out = capsys.readouterr().out
    assert f"--- {wrapper}\n+++ /dev/null" in out
    assert wrapper.read_bytes() == before


@pytest.mark.parametrize("role", ["code", "capture"])
def test_preserved_preexisting_hook_keeps_wrapper_and_bundle(home: Path, role: str) -> None:
    assert _install("--client", "cursor", "--record-sessions") == 0
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    preserved = next(
        change
        for change in receipt["installs"]["cursor"]["changes"]
        if change["kind"] == "hook_entry" and change["role"] == role
    )
    preserved["previous_present"] = True
    receipt_path.write_text(json.dumps(receipt))
    bundle = home / ".loom/code-hook" / hooks.bundle_version()
    wrapper = bundle / hooks._WRAPPER
    before = wrapper.read_bytes()
    assert _uninstall("--all") == 1
    assert wrapper.read_bytes() == before
    assert (bundle / "code-hook.json").is_file()
    remaining = json.loads(hooks.hook_config("cursor").read_text())["hooks"]
    assert remaining[preserved["event"]]


@pytest.mark.parametrize("failed_client", ["claude-code", "codex"])
def test_cli_preview_failure_does_not_block_vscode(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failed_client: str,
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.codex_config_path() if failed_client == "codex" else cli.claude_config_path()
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        '[mcp_servers.loom]\ncommand = "user-command"\n' if failed_client == "codex" else "{invalid"
    )
    before = path.read_bytes()
    assert _install("--client", failed_client, "vscode", "--no-hook", "--no-record-sessions") == 1
    assert path.read_bytes() == before
    assert not log.exists()
    assert cli.resolve_install_path("vscode").is_file()
    assert f"installed: vscode; failed: {failed_client}" in capsys.readouterr().err
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    assert set(receipt["installs"]) == {"vscode"}


def test_cli_preview_failure_still_refuses_shared_credential_conflicts(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.codex_config_path()
    path.parent.mkdir()
    path.write_text('[mcp_servers.loom]\ncommand = "user-command"\n')
    config = home / ".loom/config.json"
    config.parent.mkdir()
    config.write_text('{"url": "https://user.test", "token": "user-private"}\n')
    before = _snapshot(home)
    assert _install("--client", "codex", "cursor", "--no-record-sessions") == 1
    assert _snapshot(home) == before
    assert not log.exists()


def test_gemini_group_metadata_drift_preserves_hooks_until_forced(home: Path) -> None:
    assert _install("--client", "gemini", "--no-record-sessions") == 0
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    group = doc["hooks"]["BeforeTool"][0]
    mine = {"type": "command", "name": "user-hook", "command": "echo mine"}
    group["hooks"].append(mine)
    group["timeout"] = 999
    path.write_text(json.dumps(doc))

    assert _uninstall("--all") == 1
    assert json.loads(path.read_text())["hooks"]["BeforeTool"][0] == group
    assert _uninstall("--all", "--force") == 0
    assert json.loads(path.read_text())["hooks"]["BeforeTool"][0] == {**group, "hooks": [mine]}


@pytest.mark.parametrize("same_metadata", [False, True])
@pytest.mark.parametrize("force", [False, True])
def test_gemini_force_preserves_untracked_loom_group(
    home: Path, capsys: pytest.CaptureFixture[str], same_metadata: bool, force: bool
) -> None:
    import copy

    assert _install("--client", "gemini", "--no-record-sessions") == 0
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    tracked = doc["hooks"]["BeforeTool"][0]
    unrelated = copy.deepcopy(tracked)
    unrelated["hooks"][0]["command"] += " --user-owned"
    if not same_metadata:
        unrelated["matcher"] = "user-matcher"
    tracked["timeout"] = 999
    tracked["hooks"][0]["timeout"] = 999
    doc["hooks"]["BeforeTool"].append(unrelated)
    path.write_text(json.dumps(doc))

    _assert_ambiguous_gemini_preserved_until_disambiguated(home, capsys, tracked, unrelated, force)


@pytest.mark.parametrize("failed_client", ["claude-code", "codex"])
def test_blocked_cli_receives_no_untracked_changes_with_hooks_enabled(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_client: str
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.codex_config_path() if failed_client == "codex" else cli.claude_config_path()
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        '[mcp_servers.loom]\ncommand = "user-command"\n' if failed_client == "codex" else "{invalid"
    )
    before = _snapshot(home)
    assert _install("--client", failed_client, "gemini", "--hook", "--no-record-sessions") == 1
    after = _snapshot(home)
    assert path.read_bytes() == before[str(path.relative_to(home))]
    assert not log.exists()
    assert json.loads(hooks.hook_config("gemini").read_text())["hooks"]["BeforeTool"]
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert set(receipt["installs"]) == {"gemini"}
    tracked = {change["path"] for change in receipt["installs"]["gemini"]["changes"]}
    tracked.add(str(receipt_path))
    assert all(
        str(home / name) in tracked for name, text in after.items() if before.get(name) != text
    )


@pytest.mark.parametrize("force", [False, True])
def test_gemini_force_distinguishes_groups_with_the_same_loom_command(
    home: Path, capsys: pytest.CaptureFixture[str], force: bool
) -> None:
    import copy

    assert _install("--client", "gemini", "--no-record-sessions") == 0
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    tracked = doc["hooks"]["BeforeTool"][0]
    unrelated = copy.deepcopy(tracked)
    unrelated["matcher"] = "user-matcher"
    tracked["hooks"][0]["timeout"] = 999
    doc["hooks"]["BeforeTool"].append(unrelated)
    path.write_text(json.dumps(doc))

    _assert_ambiguous_gemini_preserved_until_disambiguated(home, capsys, tracked, unrelated, force)


def test_gemini_force_preserves_ambiguous_loom_groups(home: Path) -> None:
    import copy

    assert _install("--client", "gemini", "--no-record-sessions") == 0
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    tracked = doc["hooks"]["BeforeTool"][0]
    unrelated = copy.deepcopy(tracked)
    unrelated["matcher"] = "user-matcher"
    tracked["timeout"] = 999
    doc["hooks"]["BeforeTool"].append(unrelated)
    path.write_text(json.dumps(doc))

    assert _uninstall("--all", "--force") == 1
    assert json.loads(path.read_text())["hooks"]["BeforeTool"] == [tracked, unrelated]


@pytest.mark.parametrize("force", [False, True])
def test_duplicate_exact_gemini_groups_preserve_ownership_and_dependencies(
    home: Path, force: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    import copy

    assert _install("--client", "gemini", "--no-record-sessions") == 0
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    group = doc["hooks"]["BeforeTool"][0]
    duplicate = copy.deepcopy(group)
    doc["hooks"]["BeforeTool"].append(duplicate)
    path.write_text(json.dumps(doc))
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    dependencies = {
        Path(change["path"]): Path(change["path"]).read_bytes()
        for change in receipt["installs"]["gemini"]["changes"]
        if change["kind"] == "bundle_file"
    }
    assert dependencies
    config = home / ".loom/config.json"
    config_before = config.read_bytes()
    capsys.readouterr()

    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    assert "multiple hook groups match the receipt" in capsys.readouterr().err
    assert json.loads(path.read_text())["hooks"]["BeforeTool"] == [group, duplicate]
    assert "gemini" in json.loads(receipt_path.read_text())["installs"]
    assert config.read_bytes() == config_before
    assert all(dependency.read_bytes() == content for dependency, content in dependencies.items())


@pytest.mark.parametrize(
    "client,variable",
    [
        ("copilot", "COPILOT_HOME"),
        ("opencode", "OPENCODE_CONFIG_DIR"),
        ("opencode", "XDG_CONFIG_HOME"),
        ("codex", "CODEX_HOME"),
        ("claude-code", "CLAUDE_CONFIG_DIR"),
    ],
)
def test_relative_profiles_are_recorded_and_removed_from_the_original_directory(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str, variable: str
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    directory_a, directory_b = tmp_path / "a", tmp_path / "b"
    directory_a.mkdir()
    directory_b.mkdir()
    monkeypatch.chdir(directory_a)
    monkeypatch.setenv(variable, "profile")
    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 0
    path = cli.claude_config_path() if client == "claude-code" else cli.resolve_install_path(client)
    assert path.is_absolute() and path.is_relative_to(directory_a)
    contents = path.read_bytes()
    copied = directory_b / path.relative_to(directory_a)
    copied.parent.mkdir(parents=True)
    copied.write_bytes(contents)
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    changes = receipt["installs"][client]["changes"]
    assert all(Path(change["path"]).is_absolute() for change in changes)
    assert all(Path(d).is_absolute() for change in changes for d in change.get("created_dirs", []))
    monkeypatch.chdir(directory_b)
    assert _uninstall("--client", client) == 0
    assert not path.exists()
    assert copied.read_bytes() == contents
    if client in ("claude-code", "codex"):
        assert "mcp remove loom" in log.read_text()


@pytest.mark.parametrize("field", ["path", "created_dirs"])
@pytest.mark.parametrize("force", [False, True])
def test_relative_legacy_receipt_paths_are_refused_before_removal(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
    force: bool,
) -> None:
    assert _install("--client", "copilot", "--no-hook") == 0
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    change = receipt["installs"]["copilot"]["changes"][0]
    change[field] = "profile/mcp-config.json" if field == "path" else ["profile"]
    receipt_path.write_text(json.dumps(receipt))
    foreign = tmp_path / "profile/mcp-config.json"
    foreign.parent.mkdir()
    foreign.write_bytes(cli.resolve_install_path("copilot").read_bytes())
    before = _snapshot(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    assert "relative receipt path is ambiguous" in capsys.readouterr().err
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("client,binary_name", [("claude-code", "claude"), ("codex", "codex")])
@pytest.mark.parametrize("failure", ["missing", "nonzero", "partial"])
def test_failed_cli_refresh_keeps_registration_ownership_and_fingerprints(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: str,
    binary_name: str,
    failure: str,
) -> None:
    claude, codex, _ = _cli_home(home, tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude-profile"))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex-profile"))
    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 0
    receipt_path = home / ".loom/install-receipt.json"
    original = json.loads(receipt_path.read_text())["installs"][client]["changes"]
    registrations = [c for c in original if c["kind"] == "cli_server"]
    path = cli.claude_config_path() if client == "claude-code" else cli.codex_config_path()
    if failure == "missing":
        found = {"node": shutil.which("node"), "loom": shutil.which("loom")}
        monkeypatch.setattr(shutil, "which", found.get)
    else:
        body = "raise SystemExit(1)\n"
        if failure == "partial":
            body = (
                "from pathlib import Path\n"
                f"path = Path({str(path)!r})\n"
                "original = path.read_text()\n"
                "path.write_text(original.replace('https://loom.test', 'https://changed.test'))\n"
                + body
            )
        (claude if binary_name == "claude" else codex).write_text(f"#!{sys.executable}\n{body}")
    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 1
    updated = json.loads(receipt_path.read_text())["installs"][client]["changes"]
    assert [c for c in updated if c["kind"] == "cli_server"] == registrations
    found = {"node": shutil.which("node"), "loom": shutil.which("loom")}
    monkeypatch.setattr(shutil, "which", found.get)
    assert "https://loom.test" in path.read_text()
    assert "https://changed.test" not in path.read_text()
    assert _uninstall("--client", client) == 0
    assert not path.exists()


def _hook_dependencies(home: Path, client: str) -> dict[Path, bytes]:
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    return {
        Path(change["path"]): Path(change["path"]).read_bytes()
        for entry in receipt["installs"].values()
        if entry["client"] == client
        for change in entry["changes"]
        if change["kind"] in ("capture_wrapper", "bundle_file", "config_key")
    }


def _assert_hook_retained(
    home: Path, client: str, event: str, entries: list[object], dependencies: dict[Path, bytes]
) -> None:
    assert json.loads(hooks.hook_config(client).read_text())["hooks"][event] == entries
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    assert any(entry["client"] == client for entry in receipt["installs"].values())
    assert dependencies
    assert all(path.read_bytes() == content for path, content in dependencies.items())


@pytest.mark.parametrize("client", ["cursor", "copilot", "gemini"])
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("edited", [False, True])
def test_duplicate_hook_candidates_keep_receipt_and_dependencies(
    home: Path, client: str, force: bool, edited: bool
) -> None:
    import copy

    assert _install("--client", client, "--record-sessions") == 0
    path = hooks.hook_config(client)
    doc = json.loads(path.read_text())
    event = hooks._EVENTS[client][0]
    entries = doc["hooks"][event]
    entries.append(copy.deepcopy(entries[0]))
    if edited:
        entries[0]["timeout"] = 999
    path.write_text(json.dumps(doc))
    dependencies = _hook_dependencies(home, client)
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    _assert_hook_retained(home, client, event, entries, dependencies)


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("edited", [False, True])
def test_duplicate_gemini_commands_preserve_the_whole_group(
    home: Path, force: bool, edited: bool
) -> None:
    import copy

    assert _install("--client", "gemini", "--no-record-sessions") == 0
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    entries = doc["hooks"]["BeforeTool"]
    commands = entries[0]["hooks"]
    commands.append(copy.deepcopy(commands[0]))
    commands.append({"type": "command", "name": "mine", "command": "echo mine"})
    if edited:
        commands[0]["command"] += " --changed"
    path.write_text(json.dumps(doc))
    dependencies = _hook_dependencies(home, "gemini")
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    _assert_hook_retained(home, "gemini", "BeforeTool", entries, dependencies)


@pytest.mark.parametrize("client", ["cursor", "copilot", "gemini"])
@pytest.mark.parametrize("force", [False, True])
def test_edited_hook_command_preserves_drift_and_force_removes_only_owned_command(
    home: Path, client: str, force: bool
) -> None:
    assert _install("--client", client, "--record-sessions") == 0
    path = hooks.hook_config(client)
    doc = json.loads(path.read_text())
    event = hooks._EVENTS[client][0]
    entries = doc["hooks"][event]
    commands = entries[0]["hooks"] if client == "gemini" else entries
    command_key = "bash" if client == "copilot" else "command"
    commands[0][command_key] += " --changed"
    mine = {command_key: "echo mine", "name": "user-hook", "type": "command"}
    commands.append(mine)
    path.write_text(json.dumps(doc))
    dependencies = _hook_dependencies(home, client)
    assert _uninstall("--all", *(["--force"] if force else [])) == (0 if force else 1)
    if force:
        remaining = json.loads(path.read_text())["hooks"][event]
        assert (remaining[0]["hooks"] if client == "gemini" else remaining) == [mine]
    else:
        _assert_hook_retained(home, client, event, entries, dependencies)


@pytest.mark.parametrize("client", ["cursor", "copilot", "gemini"])
@pytest.mark.parametrize("force", [False, True])
def test_hook_with_all_identity_removed_is_unresolved_not_missing(
    home: Path, client: str, force: bool
) -> None:
    assert _install("--client", client, "--record-sessions") == 0
    path = hooks.hook_config(client)
    doc = json.loads(path.read_text())
    event = hooks._EVENTS[client][0]
    entries = doc["hooks"][event]
    if client == "gemini":
        entries[0]["hooks"] = [{"command": "echo changed"}]
    else:
        entries[:] = [{"command": "echo changed"}]
    path.write_text(json.dumps(doc))
    dependencies = _hook_dependencies(home, client)
    assert _uninstall("--all", "--purge-config", *(["--force"] if force else [])) == 1
    _assert_hook_retained(home, client, event, entries, dependencies)


@pytest.mark.parametrize("client", ["cursor", "copilot", "gemini"])
def test_absent_hook_event_does_not_leave_unresolved_ownership(home: Path, client: str) -> None:
    assert _install("--client", client, "--no-record-sessions") == 0
    path = hooks.hook_config(client)
    doc = json.loads(path.read_text())
    del doc["hooks"][hooks._EVENTS[client][0]]
    path.write_text(json.dumps(doc))
    assert _uninstall("--all") == 0
    assert not (home / ".loom/install-receipt.json").exists()
    assert _uninstall("--all") == 0


@pytest.mark.parametrize("force", [False, True])
def test_ambiguous_shared_hooks_remain_owned_after_named_client_removal(
    home: Path, force: bool
) -> None:
    import copy

    for name in ("one", "two"):
        assert _install("--client", "gemini", "--name", name, "--no-record-sessions") == 0
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    entries = doc["hooks"]["BeforeTool"]
    entries.append(copy.deepcopy(entries[0]))
    path.write_text(json.dumps(doc))
    dependencies = _hook_dependencies(home, "gemini")
    assert _uninstall("--client", "gemini", "--name", "one") == 0
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    _assert_hook_retained(home, "gemini", "BeforeTool", entries, dependencies)


@pytest.mark.parametrize("mode", [[], ["--force"], ["--diff"], ["--dry-run"]])
@pytest.mark.parametrize(
    "corruption",
    [
        "entry",
        "changes-null",
        "change",
        "unknown-kind",
        "missing-path",
        "key-path",
        "created-dirs",
        "created-sections",
        "fingerprint",
        "boolean",
        "client",
    ],
)
def test_malformed_later_receipt_entry_blocks_all_mutation(
    home: Path, capsys: pytest.CaptureFixture[str], mode: list[str], corruption: str
) -> None:
    assert _install("--client", "cursor", "zed", "--no-hook") == 0
    path = home / ".loom/install-receipt.json"
    receipt = json.loads(path.read_text())
    entry = receipt["installs"]["zed"]
    change = entry["changes"][0]
    if corruption == "entry":
        receipt["installs"]["zed"] = None
    elif corruption == "changes-null":
        entry["changes"] = None
    elif corruption == "change":
        entry["changes"][0] = []
    elif corruption == "unknown-kind":
        change["kind"] = "unknown"
    elif corruption == "missing-path":
        del change["path"]
    elif corruption == "key-path":
        change["key_path"] = ["context_servers", []]
    elif corruption == "created-dirs":
        change["created_dirs"] = None
    elif corruption == "created-sections":
        change["created_sections"] = [[{}]]
    elif corruption == "fingerprint":
        change["fingerprint"] = {}
    elif corruption == "boolean":
        change["previous_present"] = "false"
    else:
        entry["client"] = []
    path.write_text(json.dumps(receipt))
    before = _snapshot(home)
    assert _uninstall("--all", *mode) == 1
    assert "repair the receipt" in capsys.readouterr().err
    assert _snapshot(home) == before
    assert _install("--client", "copilot", "--no-hook") == 1
    assert _snapshot(home) == before


@pytest.mark.parametrize("client", ["cursor", "gemini"])
def test_missing_hook_is_distinguished_from_recorded_unowned_siblings(
    home: Path, client: str
) -> None:
    path = hooks.hook_config(client)
    event = hooks._EVENTS[client][0]
    mine: dict[str, object] = {"command": "echo mine", "matcher": "mine"}
    if client == "gemini":
        mine = {"matcher": "mine", "hooks": [{"command": "echo mine"}]}
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"hooks": {event: [mine]}}))
    assert _install("--client", client, "--no-record-sessions") == 0
    doc = json.loads(path.read_text())
    doc["hooks"][event] = [mine]
    path.write_text(json.dumps(doc))
    assert _uninstall("--all") == 0
    assert json.loads(path.read_text())["hooks"][event] == [mine]
    assert not (home / ".loom/install-receipt.json").exists()


@pytest.mark.parametrize("client", ["cursor", "copilot", "gemini"])
@pytest.mark.parametrize("force", [False, True])
def test_changed_hook_shape_keeps_receipt_and_dependencies(
    home: Path, client: str, force: bool
) -> None:
    assert _install("--client", client, "--record-sessions") == 0
    path = hooks.hook_config(client)
    doc = json.loads(path.read_text())
    event = hooks._EVENTS[client][0]
    doc["hooks"][event] = {"command": "echo changed"}
    path.write_text(json.dumps(doc))
    dependencies = _hook_dependencies(home, client)
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    assert json.loads(path.read_text())["hooks"][event] == doc["hooks"][event]
    assert (home / ".loom/install-receipt.json").exists()
    assert all(path.read_bytes() == content for path, content in dependencies.items())


@pytest.mark.parametrize(
    "field", ["nested_fingerprints", "command_fingerprints", "group_fingerprint"]
)
def test_invalid_hook_receipt_metadata_blocks_external_cli_removal(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "claude-code", "gemini", "--no-record-sessions") == 0
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    change = next(c for c in receipt["installs"]["gemini"]["changes"] if c["kind"] == "hook_entry")
    change[field] = {"invalid": True}
    receipt_path.write_text(json.dumps(receipt))
    before = _snapshot(home)
    log_before = log.read_bytes()
    assert _uninstall("--client", "claude-code", "--force") == 1
    assert _snapshot(home) == before
    assert log.read_bytes() == log_before


@pytest.mark.parametrize("client,binary_name", [("claude-code", "claude"), ("codex", "codex")])
def test_failed_named_registration_refresh_does_not_rewrite_other_owners(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: str,
    binary_name: str,
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    for name in ("one", "two"):
        assert (
            _install("--client", client, "--name", name, "--no-hook", "--no-record-sessions") == 0
        )
    receipt_path = home / ".loom/install-receipt.json"
    before = json.loads(receipt_path.read_text())
    found = {name: shutil.which(name) for name in ("node", "loom", "claude", "codex")}
    found.pop(binary_name)
    monkeypatch.setattr(shutil, "which", found.get)
    assert _install("--client", client, "--name", "two", "--no-hook", "--no-record-sessions") == 1
    assert json.loads(receipt_path.read_text()) == before
    assert _uninstall("--client", client, "--name", "two") == 0
    receipt = json.loads(receipt_path.read_text())
    assert set(receipt["installs"]) == {f"{client}/one"}
    assert _uninstall("--all") == 0


@pytest.mark.parametrize("mode", ["--dry-run", "--diff"])
def test_ambiguous_hook_preview_retains_receipt_and_dependencies(home: Path, mode: str) -> None:
    import copy

    assert _install("--client", "cursor", "--record-sessions") == 0
    path = hooks.hook_config("cursor")
    doc = json.loads(path.read_text())
    entries = doc["hooks"]["preToolUse"]
    entries.append(copy.deepcopy(entries[0]))
    path.write_text(json.dumps(doc))
    before = _snapshot(home)
    dependencies = _hook_dependencies(home, "cursor")
    assert _uninstall("--all", "--force", mode) == 1
    assert _snapshot(home) == before
    _assert_hook_retained(home, "cursor", "preToolUse", entries, dependencies)


@pytest.mark.parametrize("scenario", ["same-command", "changed-command", "changed-both"])
@pytest.mark.parametrize("force", [False, True])
def test_gemini_ambiguous_groups_can_be_retried_after_manual_disambiguation(
    home: Path, capsys: pytest.CaptureFixture[str], scenario: str, force: bool
) -> None:
    import copy

    assert _install("--client", "gemini", "--no-record-sessions") == 0
    receipt_path = home / ".loom/install-receipt.json"
    receipt_before = json.loads(receipt_path.read_text())
    path = hooks.hook_config("gemini")
    doc = json.loads(path.read_text())
    tracked = doc["hooks"]["BeforeTool"][0]
    other = copy.deepcopy(tracked)
    tracked["hooks"][0]["timeout"] = 999
    if scenario != "same-command":
        tracked["timeout"] = 999
        other["hooks"][0]["command"] += " --user-owned"
    if scenario != "changed-command":
        other["matcher"] = "user-matcher"
    doc["hooks"]["BeforeTool"].append(other)
    path.write_text(json.dumps(doc))
    changes = receipt_before["installs"]["gemini"]["changes"]
    receipt_before["installs"]["gemini"]["changes"] = [
        c
        for c in changes
        if c["kind"] != "mcp_entry"
        and not (c["kind"] == "hook_entry" and c["event"] == "SessionEnd")
    ]
    dependencies = _hook_dependencies(home, "gemini")
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    assert "multiple hook groups match the receipt" in capsys.readouterr().err
    _assert_hook_retained(home, "gemini", "BeforeTool", [tracked, other], dependencies)
    assert json.loads(receipt_path.read_text()) == receipt_before

    # The user removes the extra copy; the remaining edited hook still requires force.
    doc = json.loads(path.read_text())
    mine = {"matcher": "mine", "hooks": [{"name": "mine", "command": "echo mine"}]}
    doc["hooks"]["BeforeTool"] = [tracked, mine]
    path.write_text(json.dumps(doc))
    assert _uninstall("--all") == 1
    _assert_hook_retained(home, "gemini", "BeforeTool", [tracked, mine], dependencies)
    assert json.loads(receipt_path.read_text()) == receipt_before
    assert _uninstall("--all", "--force") == 0
    assert json.loads(path.read_text())["hooks"]["BeforeTool"] == [mine]
    assert not receipt_path.exists()
    assert all(not dependency.exists() for dependency in dependencies)


def _complete_snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }


@pytest.mark.parametrize("client", ["zed", "opencode"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("comment", ["// user comment", "/* user comment */"])
@pytest.mark.parametrize("placement", ["inside", "before-value", "outer-parent"])
def test_removal_keeps_commented_created_jsonc_sections(
    home: Path, client: str, newline: str, comment: str, placement: str
) -> None:
    assert _install("--client", client, "--no-hook") == 0
    path = cli.resolve_install_path(client)
    text = path.read_bytes().decode()
    section = '"context_servers": {' if client == "zed" else '"servers": {'
    if placement == "inside":
        text = text.replace(section, section + "\n      " + comment)
    else:
        if placement == "outer-parent" and client == "opencode":
            section = '"mcp": {'
        text = text.replace(section, section[:-1] + comment + "\n      {")
    text = text.replace("\n", newline)
    path.write_bytes(text.encode())
    before = _complete_snapshot(home)
    assert _uninstall("--all", "--diff") == 0
    assert _complete_snapshot(home) == before
    assert _uninstall("--all") == 0
    remaining = path.read_bytes().decode()
    assert comment in remaining
    assert (section if placement == "inside" else section[:-1] + comment) in remaining
    if newline == "\r\n":
        assert "\n" not in remaining.replace("\r\n", "")
    from server.cli.jsonc_edit import load_object

    expected = {"context_servers": {}} if client == "zed" else {"mcp": {"servers": {}}}
    if client == "opencode" and placement == "outer-parent":
        expected = {"mcp": {}}
    assert load_object(remaining) == expected


@pytest.mark.parametrize("client", ["cursor", "gemini", "vscode", "zed", "opencode", "claude-code"])
@pytest.mark.parametrize("value", [None, [], "user-value", 17])
@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--diff"]])
def test_invalid_mcp_parent_is_refused_without_any_writes(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: str,
    value: object,
    mode: list[str],
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.claude_config_path() if client == "claude-code" else cli.resolve_install_path(client)
    section = {"vscode": "servers", "zed": "context_servers", "opencode": "mcp"}.get(
        client, "mcpServers"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({section: value, "mine": True}))
    before = _complete_snapshot(home)
    assert _install("--client", client, "--no-record-sessions", *mode) == 1
    assert _complete_snapshot(home) == before
    assert not log.exists()


@pytest.mark.parametrize("section", ["env", "nested-opencode"])
@pytest.mark.parametrize("value", [None, [], "user-value"])
def test_invalid_nested_parent_is_refused_before_cli_or_hook_writes(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    value: object,
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    client = "claude-code" if section == "env" else "opencode"
    path = cli.claude_settings_path() if section == "env" else cli.resolve_install_path(client)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"env": value} if section == "env" else {"mcp": {"servers": value}}))
    before = _complete_snapshot(home)
    assert _install("--client", client, "--no-record-sessions") == 1
    assert _complete_snapshot(home) == before
    assert not log.exists()


@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--diff"]])
def test_unowned_capture_wrapper_conflict_is_refused_before_writes(
    home: Path, mode: list[str]
) -> None:
    wrapper = hooks.bundles_dir() / hooks.bundle_version() / hooks._WRAPPER
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("#!/bin/sh\necho user-owned\n")
    before = _complete_snapshot(home)
    assert _install("--client", "cursor", "--record-sessions", *mode) == 1
    assert _complete_snapshot(home) == before


@pytest.mark.parametrize("force", [False, True])
def test_copilot_install_and_removal_preserve_user_commands_and_root_settings(
    home: Path, force: bool
) -> None:
    path = hooks.hook_config("copilot")
    path.parent.mkdir(parents=True)
    mine = {"type": "command", "bash": "echo mine"}
    original = {"version": 7, "custom": {"keep": True}, "hooks": {"preToolUse": [mine]}}
    path.write_text(json.dumps(original))
    before = _complete_snapshot(home)
    assert _install("--client", "copilot", "--diff") == 0
    assert _complete_snapshot(home) == before
    assert _install("--client", "copilot") == 0
    installed = json.loads(path.read_text())
    assert installed["version"] == 7 and installed["custom"] == original["custom"]
    assert mine in installed["hooks"]["preToolUse"]
    assert _uninstall("--all", *(["--force"] if force else [])) == 0
    assert json.loads(path.read_text()) == original


@pytest.mark.parametrize("failure", ["write", "unlink"])
@pytest.mark.parametrize("force", [False, True])
def test_config_commit_failure_keeps_dependencies_and_retryable_receipt(
    home: Path, monkeypatch: pytest.MonkeyPatch, failure: str, force: bool
) -> None:
    import server.cli.uninstall as removal

    assert _install("--client", "cursor", "--record-sessions") == 0
    path = hooks.hook_config("cursor")
    if failure == "write":
        doc = json.loads(path.read_text())
        doc["mine"] = True
        path.write_text(json.dumps(doc))
    before = path.read_bytes()
    dependencies = _hook_dependencies(home, "cursor")
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    write, unlink = removal.write_private, Path.unlink

    def refuse_write(target: Path, *args, **kwargs):
        if target == path:
            raise PermissionError("config write refused")
        return write(target, *args, **kwargs)

    def refuse_unlink(target: Path, *args, **kwargs):
        if target == path:
            raise PermissionError("config removal refused")
        return unlink(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(removal, "write_private", refuse_write)
        patch.setattr(Path, "unlink", refuse_unlink)
        assert _uninstall("--all", *(["--force"] if force else [])) == 1
    assert path.read_bytes() == before
    assert json.loads(receipt_path.read_text()) == receipt
    assert all(path.read_bytes() == data for path, data in dependencies.items())
    assert _uninstall("--all", *(["--force"] if force else [])) == 0
    assert not receipt_path.exists()
    assert all(not path.exists() for path in dependencies)


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--diff"]])
def test_untracked_cross_client_hook_keeps_wrapper_bundle_config_and_ownership(
    home: Path, force: bool, mode: list[str]
) -> None:
    assert _install("--client", "cursor", "--record-sessions") == 0
    wrapper = hooks.bundles_dir() / hooks.bundle_version() / hooks._WRAPPER
    gemini = hooks.hook_config("gemini")
    gemini.parent.mkdir(parents=True)
    doc = {"hooks": {"BeforeTool": [{"hooks": [{"command": str(wrapper)}]}]}}
    gemini.write_text(json.dumps(doc))
    dependencies = _hook_dependencies(home, "cursor")
    before = _complete_snapshot(home)
    assert _uninstall("--all", *(["--force"] if force else []), *mode) == 1
    if mode:
        assert _complete_snapshot(home) == before
    assert json.loads(gemini.read_text()) == doc
    assert all(path.read_bytes() == data for path, data in dependencies.items())
    assert "cursor" in json.loads((home / ".loom/install-receipt.json").read_text())["installs"]
    gemini.unlink()
    assert _uninstall("--all", *(["--force"] if force else [])) == 0
    assert all(not path.exists() for path in dependencies)


@pytest.mark.parametrize("order", [("cursor", "gemini"), ("gemini", "cursor")])
def test_cross_client_removal_commits_all_references_before_bundle_deletion(
    home: Path, monkeypatch: pytest.MonkeyPatch, order: tuple[str, str]
) -> None:
    assert _install("--client", *order, "--record-sessions") == 0
    unlink = Path.unlink
    deleted = []
    root = hooks.bundles_dir()

    def observe(path: Path, *args, **kwargs):
        if path.is_relative_to(root):
            for client in order:
                config = hooks.hook_config(client)
                assert not config.exists() or not hooks._OURS.search(config.read_text())
            deleted.append(path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", observe)
    assert _uninstall("--client", *order) == 0
    assert deleted


def test_install_preserves_untracked_old_bundle_files_and_preview_agrees(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = hooks.bundles_dir() / "0.0.1/mine.txt"
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"user-owned\x00bytes")
    before = _complete_snapshot(home)
    capsys.readouterr()
    assert _install("--client", "opencode", "--diff") == 0
    preview = capsys.readouterr().out
    assert _complete_snapshot(home) == before
    assert f"--- {mine}" not in preview
    assert _install("--client", "opencode") == 0
    assert mine.read_bytes() == before[str(mine.relative_to(home))]


def test_bundle_pruning_previews_only_unchanged_owned_files(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.cli import install_diff

    with monkeypatch.context() as patch:
        patch.setattr(hooks, "bundle_version", lambda: "0.0.1")
        assert _install("--client", "opencode") == 0
    old = hooks.bundles_dir() / "0.0.1"
    mine = old / "mine.txt"
    mine.write_text("mine")
    modified = old / "code-hook.json"
    modified.write_bytes(modified.read_bytes() + b"\n")
    before = _complete_snapshot(home)
    capsys.readouterr()
    rendered = install_diff.render_preview
    planned = []

    def capture_receipt(preview, **kwargs):
        planned.append(json.loads(preview.read(home / ".loom/install-receipt.json")))
        return rendered(preview, **kwargs)

    monkeypatch.setattr(install_diff, "render_preview", capture_receipt)
    assert _install("--client", "opencode", "--diff") == 0
    preview = capsys.readouterr().out
    assert _complete_snapshot(home) == before
    assert _install("--client", "opencode") == 0
    after = _complete_snapshot(home)
    removed = set(before) - set(after)
    assert removed
    for name in removed:
        assert f"--- {home / name}\n+++ /dev/null" in preview
    for path in (mine, modified):
        assert path.read_bytes() == before[str(path.relative_to(home))]
        assert f"--- {path}\n+++ /dev/null" not in preview
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    for recorded in (receipt, planned[0]):
        paths = {
            change["path"] for entry in recorded["installs"].values() for change in entry["changes"]
        }
        assert str(modified) in paths
        assert paths.isdisjoint(str(home / name) for name in removed)
    replacement = old / "hooks/loom-code-shunt.mjs"
    assert not replacement.exists()
    replacement.parent.mkdir(parents=True, exist_ok=True)
    replacement.write_text("// user replacement")
    assert _uninstall("--all", "--force") == 0
    assert replacement.read_text() == "// user replacement"


def test_receipt_failure_restores_a_pruned_bundle(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.cli.install_receipt as receipts

    with monkeypatch.context() as patch:
        patch.setattr(hooks, "bundle_version", lambda: "0.0.1")
        assert _install("--client", "opencode") == 0
    before = _complete_snapshot(home)

    def fail(*args, **kwargs):
        raise OSError("receipt publication failed")

    monkeypatch.setattr(receipts, "save_receipt", fail)
    assert _install("--client", "opencode") == 1
    assert _complete_snapshot(home) == before


@pytest.mark.parametrize("modified", [False, True])
def test_same_version_bundle_update_preserves_extras_and_refuses_drift(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, modified: bool
) -> None:
    assert _install("--client", "opencode") == 0
    target = hooks.bundles_dir() / hooks.bundle_version()
    extra = target / "user/keep.bin"
    extra.parent.mkdir()
    extra.write_bytes(b"untracked\xff")
    source = tmp_path / "shipped"
    shutil.copytree(hooks.BUNDLE, source)
    manifest = source / "code-hook.json"
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    installed = target / "code-hook.json"
    if modified:
        installed.write_bytes(installed.read_bytes() + b"  \n")
    monkeypatch.setattr(hooks, "BUNDLE", source)
    before = _complete_snapshot(home)
    assert _install("--client", "opencode", "--diff") == (1 if modified else 0)
    assert _complete_snapshot(home) == before
    assert _install("--client", "opencode") == (1 if modified else 0)
    assert extra.read_bytes() == before[str(extra.relative_to(home))]
    if modified:
        assert _complete_snapshot(home) == before
    else:
        assert installed.read_bytes() == manifest.read_bytes()


def test_bundle_pruning_preserves_unowned_source_path_collisions(home: Path) -> None:
    path = hooks.bundles_dir() / hooks.bundle_version() / "code-hook.json"
    path.parent.mkdir(parents=True)
    path.write_text("user content")
    before = _complete_snapshot(home)
    with pytest.raises(hooks.HookInstallError, match="unowned or modified"):
        hooks.install_bundle(dry_run=False)
    assert _complete_snapshot(home) == before


def test_install_capture_disable_keeps_wrapper_referenced_by_another_client(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _install("--client", "cursor", "--record-sessions") == 0
    wrapper = hooks.bundles_dir() / hooks.bundle_version() / hooks._WRAPPER
    before_wrapper = wrapper.read_bytes()
    config = hooks.hook_config("gemini")
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"hooks": {"BeforeTool": [{"hooks": [{"command": str(wrapper)}]}]}})
    )
    before = _complete_snapshot(home)
    capsys.readouterr()
    assert _install("--client", "cursor", "--no-record-sessions", "--diff") == 0
    preview = capsys.readouterr().out
    assert _complete_snapshot(home) == before
    assert f"--- {wrapper}\n+++ /dev/null" not in preview
    assert _install("--client", "cursor", "--no-record-sessions") == 0
    assert wrapper.read_bytes() == before_wrapper
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    assert any(c["path"] == str(wrapper) for c in receipt["installs"]["cursor"]["changes"])


@pytest.mark.parametrize("client", ["zed", "opencode"])
def test_inline_parent_comments_and_unrelated_jsonc_bytes_survive_removal(
    home: Path, client: str
) -> None:
    from server.cli.jsonc_edit import load_object

    assert _install("--client", client, "--no-hook") == 0
    path = cli.resolve_install_path(client)
    doc = load_object(path.read_text())
    if client == "zed":
        member = '"loom":' + json.dumps(doc["context_servers"]["loom"])
        prefix = '{"context_servers":{/* keep parent */'
    else:
        member = '"servers":' + json.dumps(doc["mcp"]["servers"])
        prefix = '{"mcp":{/* keep parent */'
    suffix = '}, "mine" : true}\r\n'
    path.write_bytes((prefix + member + suffix).encode())
    assert _uninstall("--all") == 0
    assert path.read_bytes() == (prefix + suffix).encode()


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_conflicting_cli_preview_uses_apply_client_plan(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    client: str,
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.codex_config_path() if client == "codex" else cli.claude_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[mcp_servers.loom]\ncommand = "mine"\n' if client == "codex" else "{invalid")
    before = _complete_snapshot(home)
    capsys.readouterr()
    assert _install("--client", client, "vscode", "--no-record-sessions", "--diff") == 1
    preview = capsys.readouterr()
    assert _complete_snapshot(home) == before
    assert not log.exists()
    assert str(home / ".loom/config.json") not in preview.out
    assert str(cli.resolve_install_path("vscode")) in preview.out
    assert _install("--client", client, "vscode", "--no-record-sessions") == 1
    after = _complete_snapshot(home)
    for name in set(after) - set(before):
        assert str(home / name) in preview.out
    assert not (home / ".loom/config.json").exists()
    assert not log.exists()


@pytest.mark.parametrize(
    "text",
    [
        '{"args": ["--header", "X-Custom: EXISTING-SECRET"]}',
        '{"args": ["-H", /* note */ "X-Custom: EXISTING-SECRET"]}',
        '{"args": ["--header=X-Custom: EXISTING-SECRET"]}',
        '{"apiKey": /* comment */ "EXISTING-SECRET"}',
        '{"apiKey": // comment\n "EXISTING-SECRET"}',
        'args = ["--header", "X-Custom: EXISTING-SECRET"]\n',
        "args = ['--header', 'X-Custom: EXISTING-SECRET']\n",
        "args = ['-H=X-Custom: EXISTING-SECRET']\n",
        '{"Headers": {"X-Custom": "EXISTING-SECRET"}}',
        '{"credentials": {"material": ["EXISTING-SECRET"]}}',
        r'{"url": "https://example.test/mcp\u003ftoken\u003dEXISTING-SECRET"}',
        r'{"url": "https://example.test/mcp?token=EXISTING-SECRET"}',
    ],
)
def test_phase3_credentials_are_redacted_in_unified_previews(text: str) -> None:
    from server.cli.install_diff import redact_text, unified_diff

    assert "EXISTING-SECRET" not in redact_text(text)
    preview = unified_diff(Path("client.jsonc"), text, text + "\n")
    assert "EXISTING-SECRET" not in preview
    assert "<redacted>" in preview


def test_preview_redacts_unparseable_multiline_credentials() -> None:
    from server.cli.install_diff import unified_diff

    preview = unified_diff(Path("client.json"), None, '{"token": "first-private\nlast-private"}')
    assert "<redacted>" in preview
    assert "first-private" not in preview
    assert "last-private" not in preview


def test_preview_preserves_unrelated_escaped_url_parameters() -> None:
    from server.cli.install_diff import redact_text

    text = r'{"url": "https://example.test/mcp?token=private\u0026toolset=coding#section"}'
    assert redact_text(text) == text.replace("private", "<redacted>")


def test_preview_redacts_numeric_header_values() -> None:
    from server.cli.install_diff import redact_text

    text = '{"headers": {"X-Custom": 987654}, "timeout": 123}'
    assert redact_text(text) == text.replace("987654", '"<redacted>"')


@pytest.mark.parametrize("client", ["claude-code", "codex"])
@pytest.mark.parametrize("mode", ["dry-run", "missing", "error"])
def test_cli_instructions_and_errors_redact_url_credentials(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    client: str,
    mode: str,
) -> None:
    import subprocess

    url = "https://user-private:pass-private@loom.test?token=query-private"
    found = {"claude": "/fake/claude", "codex": "/fake/codex"}
    monkeypatch.setattr(
        shutil, "which", lambda name: None if mode == "missing" else found.get(name)
    )
    calls = []

    def fail(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, stdout=url + "\n", stderr=url + "\n")

    monkeypatch.setattr(subprocess, "run", fail)
    install = cli._install_codex_mcp if client == "codex" else cli._install_claude_code_mcp
    assert install(server_url=url, name="loom", dry_run=mode == "dry-run", toolset="coding") == (
        mode == "dry-run"
    )
    output = capsys.readouterr()
    for secret in ("user-private", "pass-private", "query-private"):
        assert secret not in output.out + output.err
    if mode == "error":
        assert calls and url.split("?")[0] in " ".join(calls[0])
        assert "exited 1" in output.err
    else:
        assert not calls
    assert not (home / ".loom/install-receipt.json").exists()


@pytest.mark.parametrize("partial", [False, True])
def test_codex_capture_failure_preserves_registration_and_independent_hook_writes(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    partial: bool,
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    capture = cli._install_codex_capture

    def fail(*args, **kwargs):
        if kwargs["dry_run"]:
            return capture(*args, **kwargs)
        if partial:
            capture(*args, **kwargs)
        raise OSError("capture failed with " + TOKEN)

    with monkeypatch.context() as patch:
        patch.setattr(cli, "_install_codex_capture", fail)
        assert _install("--client", "codex", "gemini", "--no-record-sessions") == 1
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    assert any(c["kind"] == "cli_server" for c in receipt["installs"]["codex"]["changes"])
    assert json.loads(hooks.hook_config("gemini").read_text())["hooks"]["BeforeTool"]
    tracked = {c["path"] for e in receipt["installs"].values() for c in e["changes"]}
    assert all(
        str(home / name) in tracked
        for name in _complete_snapshot(home)
        if name != ".loom/install-receipt.json"
    )
    # The fake Codex CLI appends on add, so retry capture without duplicating registration.
    assert capture(
        "https://loom.test",
        TOKEN,
        dry_run=False,
        record_sessions=cli.RecordSessions(False, ["codex"]),
    )
    assert _uninstall("--all") == 0
    assert not (home / ".loom/install-receipt.json").exists()


@pytest.mark.parametrize("failure", ["self-test", "hook-write"])
def test_partial_cursor_resources_are_receipted_and_removable(
    home: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    before = _complete_snapshot(home)

    def fail(*args, **kwargs):
        raise hooks.HookInstallError("simulated hook failure")

    with monkeypatch.context() as patch:
        if failure == "self-test":
            patch.setattr(hooks, "_cursor_self_test", fail)
        else:
            patch.setattr(hooks._Install, "_write", fail)
        assert _install("--client", "cursor", "--record-sessions") == 1
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    changes = receipt["installs"]["cursor"]["changes"]
    tracked = {c["path"] for c in changes}
    assert any(c["kind"] == "bundle_file" for c in changes)
    assert any(c["kind"] == "config_key" for c in changes)
    for name in set(_complete_snapshot(home)) - set(before) - {".loom/install-receipt.json"}:
        assert str(home / name) in tracked
    if failure == "hook-write":
        assert any(c["kind"] == "capture_wrapper" for c in changes)
    snapshot = _complete_snapshot(home)
    assert _uninstall("--all", "--diff") == 0
    assert _complete_snapshot(home) == snapshot
    assert _uninstall("--all") == 0
    assert _complete_snapshot(home) == before
    assert _install("--client", "cursor", "--record-sessions") == 0
    assert _uninstall("--all") == 0


@pytest.mark.parametrize("client", ["vscode", "zed"])
def test_existing_header_args_and_commented_secrets_do_not_leak_to_install_output(
    home: Path, capsys: pytest.CaptureFixture[str], client: str
) -> None:
    path = cli.resolve_install_path(client)
    path.parent.mkdir(parents=True)
    section = "servers" if client == "vscode" else "context_servers"
    secret = (
        '"args": ["--header", "X-Custom: EXISTING-SECRET"]'
        if client == "vscode"
        else '"apiKey": /* comment */ "EXISTING-SECRET"'
    )
    path.write_text('{"' + section + '": {"mine": {' + secret + "}}}\n")
    before = _complete_snapshot(home)
    capsys.readouterr()
    assert _install("--client", client, "--no-hook", "--diff") == 0
    output = capsys.readouterr()
    assert "EXISTING-SECRET" not in output.out + output.err
    assert "<redacted>" in output.out
    assert _complete_snapshot(home) == before


@pytest.mark.parametrize("client", ["copilot", "cursor"])
@pytest.mark.parametrize(
    "metadata", ["missing", "invalid-json", "missing-version", "invalid-version"]
)
@pytest.mark.parametrize("mode", ["", "--dry-run", "--diff"])
def test_unavailable_bundle_metadata_is_controlled_and_preserves_existing_ownership(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    client: str,
    metadata: str,
    mode: str,
) -> None:
    assert _install("--client", client, "--no-record-sessions") == 0
    receipt_path = home / ".loom/install-receipt.json"
    original = json.loads(receipt_path.read_text())["installs"][client]
    bundle = tmp_path / "unavailable-bundle"
    bundle.mkdir()
    if metadata != "missing":
        contents = {
            "invalid-json": "{invalid",
            "missing-version": "{}",
            "invalid-version": '{"version": "../invalid"}',
        }
        (bundle / "code-hook.json").write_text(contents[metadata])
    monkeypatch.setattr(hooks, "BUNDLE", bundle)
    before = _complete_snapshot(home)
    capsys.readouterr()
    assert (
        _install("--client", client, "vscode", "--no-record-sessions", *([mode] if mode else []))
        == 1
    )
    output = capsys.readouterr()
    assert f"ERROR ({client}):" in output.err
    assert "bundle" in output.err
    if mode:
        assert _complete_snapshot(home) == before
    else:
        assert cli.resolve_install_path("vscode").is_file()
        assert json.loads(receipt_path.read_text())["installs"][client] == original
        for name, contents in before.items():
            if name != ".loom/install-receipt.json":
                assert (home / name).read_bytes() == contents


@pytest.mark.parametrize("mode", ["", "--dry-run", "--diff"])
def test_missing_bundle_on_first_install_keeps_independent_client_available(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    monkeypatch.setattr(hooks, "BUNDLE", tmp_path / "absent")
    before = _complete_snapshot(home)
    capsys.readouterr()
    assert (
        _install("--client", "cursor", "vscode", "--no-record-sessions", *([mode] if mode else []))
        == 1
    )
    output = capsys.readouterr()
    assert "ERROR (cursor): this loom has no code-hook bundle" in output.err
    assert not hooks.bundles_dir().exists()
    if mode:
        assert _complete_snapshot(home) == before
    else:
        assert cli.resolve_install_path("vscode").is_file()
        receipt = json.loads((home / ".loom/install-receipt.json").read_text())
        assert set(receipt["installs"]) == {"cursor", "vscode"}
        assert all(
            c["kind"] == "mcp_entry" for e in receipt["installs"].values() for c in e["changes"]
        )


def test_completed_bundle_writes_stay_tracked_when_metadata_becomes_unavailable(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _complete_snapshot(home)

    def fail_after_copy(*args, **kwargs):
        patch.setattr(hooks, "BUNDLE", tmp_path / "absent")
        raise hooks.HookInstallError("metadata disappeared after bundle copy")

    with monkeypatch.context() as patch:
        patch.setattr(hooks, "_cursor_self_test", fail_after_copy)
        assert _install("--client", "cursor", "--no-record-sessions") == 1
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    changes = receipt["installs"]["cursor"]["changes"]
    tracked = {change["path"] for change in changes}
    assert any(change["kind"] == "bundle_file" for change in changes)
    assert any(change["kind"] == "config_key" for change in changes)
    for name in set(_complete_snapshot(home)) - set(before) - {".loom/install-receipt.json"}:
        assert str(home / name) in tracked
    assert _uninstall("--all") == 0
    assert _complete_snapshot(home) == before


def _assert_ambiguous_gemini_preserved_until_disambiguated(
    home: Path,
    capsys: pytest.CaptureFixture[str],
    tracked: dict[str, object],
    duplicate: dict[str, object],
    force: bool,
) -> None:
    path = hooks.hook_config("gemini")
    receipt_path = home / ".loom/install-receipt.json"
    receipt_before = json.loads(receipt_path.read_text())
    changes = receipt_before["installs"]["gemini"]["changes"]
    receipt_before["installs"]["gemini"]["changes"] = [
        c
        for c in changes
        if c["kind"] != "mcp_entry"
        and not (c["kind"] == "hook_entry" and c["event"] == "SessionEnd")
    ]
    dependencies = _hook_dependencies(home, "gemini")
    capsys.readouterr()
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    assert "multiple hook groups match the receipt" in capsys.readouterr().err
    _assert_hook_retained(home, "gemini", "BeforeTool", [tracked, duplicate], dependencies)
    assert json.loads(receipt_path.read_text()) == receipt_before

    doc = json.loads(path.read_text())
    doc["hooks"]["BeforeTool"].remove(duplicate)
    path.write_text(json.dumps(doc))
    # Disambiguation establishes a single target; its recorded drift still needs force.
    assert _uninstall("--all") == 1
    _assert_hook_retained(home, "gemini", "BeforeTool", [tracked], dependencies)
    assert json.loads(receipt_path.read_text()) == receipt_before
    assert _uninstall("--all", "--force") == 0
    assert not path.exists()
    assert not receipt_path.exists()
    assert all(not dependency.exists() for dependency in dependencies)


@pytest.mark.parametrize("force", [False, True])
def test_ambiguous_capture_entries_keep_their_wrapper_under_force(home: Path, force: bool) -> None:
    import copy

    assert _install("--client", "cursor", "--record-sessions") == 0
    path = hooks.hook_config("cursor")
    doc = json.loads(path.read_text())
    capture = next(
        entry for entry in doc["hooks"]["sessionEnd"] if hooks._CAPTURE.search(entry["command"])
    )
    doc["hooks"]["sessionEnd"].append(copy.deepcopy(capture))
    path.write_text(json.dumps(doc))
    receipt_path = home / ".loom/install-receipt.json"
    receipt_before = json.loads(receipt_path.read_text())
    changes = receipt_before["installs"]["cursor"]["changes"]
    receipt_before["installs"]["cursor"]["changes"] = [
        c
        for c in changes
        if c["kind"] != "mcp_entry" and not (c["kind"] == "hook_entry" and c["role"] == "code")
    ]
    dependencies = _hook_dependencies(home, "cursor")
    assert any(path.name == "loom-session-hook.sh" for path in dependencies)
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    remaining = json.loads(path.read_text())["hooks"]["sessionEnd"]
    assert remaining.count(capture) == 2
    assert json.loads(receipt_path.read_text()) == receipt_before
    assert all(path.read_bytes() == content for path, content in dependencies.items())


@pytest.mark.parametrize("source", ["environment", "config", "file"])
def test_uninstall_preview_masks_looked_up_credentials_without_exposing_them(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    from server.cli.install_diff import InstallPreview
    from server.cli.uninstall import _print_preview

    secret = "opaque-preview-private-value"
    monkeypatch.delenv("LOOM_API_KEY_FILE", raising=False)
    if source == "environment":
        monkeypatch.setenv("LOOM_API_KEY", secret)
    else:
        (home / ".loom").mkdir()
        path = home / ".loom" / ("config.json" if source == "config" else "token")
        path.write_text(json.dumps({"token": secret}) if source == "config" else secret)
    preview = InstallPreview()
    preview.note("opaque value: " + secret)
    preview.add(home / "example.json", json.dumps({"opaque": secret}), None)
    before = _complete_snapshot(home)
    _print_preview(preview)
    output = capsys.readouterr()
    assert secret not in output.out + output.err
    assert "opaque value: <redacted>" in output.out
    assert _complete_snapshot(home) == before


@pytest.mark.parametrize("token", [None, "a-persons-token"])
@pytest.mark.parametrize("name", [None, "", "custom"])
def test_agent_mode_refusal_accepts_missing_or_empty_install_options(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    token: str | None,
    name: str | None,
) -> None:
    monkeypatch.setattr(cli, "agent_mode", lambda: True)
    before = _complete_snapshot(home)
    args = argparse.Namespace(token=token, name=name)
    assert cli._cmd_install(args) == 2
    assert "not installing in agent mode" in capsys.readouterr().err
    assert args.name == (name or "loom")
    assert _complete_snapshot(home) == before


def test_auto_detect_diff_on_a_terminal_never_prompts(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_detect_installed_clients", lambda: ["cursor"])
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail(prompt))
    before = _complete_snapshot(home)
    assert _install("--diff") == 0
    output = capsys.readouterr()
    assert "To add the code hook:" in output.out
    assert "--client cursor" in output.out
    assert TOKEN not in output.out + output.err
    assert _complete_snapshot(home) == before


def test_recording_preference_is_reloaded_when_no_answer_was_obtained(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "codex", "--no-record-sessions") == 0
    config = home / ".loom/config.json"
    prepare = cli._install_decisions

    def select(*args, **kwargs):
        prepare(*args, **kwargs)
        doc = json.loads(config.read_text())
        doc["record_sessions"] = True
        config.write_text(json.dumps(doc))

    monkeypatch.setattr(cli, "_install_decisions", select)
    monkeypatch.setattr(cli, "_install_codex_mcp", lambda **kwargs: True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail(prompt))
    assert _install("--client", "codex") == 0
    assert json.loads(config.read_text())["record_sessions"] is True


def test_recording_eof_does_not_prompt_again_under_the_lock(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    asked = []

    def end_input(prompt):
        asked.append(prompt)
        raise EOFError

    monkeypatch.setattr("builtins.input", end_input)
    assert _install("--client", "codex", "cursor") == 0
    assert len(asked) == 1
    assert "record_sessions" not in json.loads((home / ".loom/config.json").read_text())


def test_capture_prompt_answer_does_not_change_claude_plugin_preferences(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "y")
    assert _install("--client", "codex", "claude-code") == 0
    assert len(asked) == 1
    assert json.loads((home / ".loom/config.json").read_text())["record_sessions"] is True
    env = json.loads(cli.claude_settings_path().read_text())["env"]
    assert "LOOM_RECORD_SESSIONS" not in env


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("reply", ["y", "n"])
@pytest.mark.parametrize("flag", [None, False, True])
def test_cursor_consent_does_not_override_a_preceding_codex_preference(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored: bool,
    reply: str,
    flag: bool | None,
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert (
        _install("--client", "codex", "--record-sessions" if stored else "--no-record-sessions")
        == 0
    )
    monkeypatch.setattr(cli, "_install_codex_mcp", lambda **kwargs: True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or reply)
    flags = [] if flag is None else ["--record-sessions" if flag else "--no-record-sessions"]
    assert _install("--client", "codex", "cursor", *flags) == 0
    assert len(asked) == (1 if flag is None else 0)
    assert json.loads((home / ".loom/config.json").read_text())["record_sessions"] is (
        stored if flag is None else flag
    )
    assert hooks.cursor_capture_installed() is (reply == "y" if flag is None else flag)


@pytest.mark.parametrize("client", ["claude-code", "codex"])
@pytest.mark.parametrize("outcome", ["success", "receipt error", "both errors"])
def test_cli_removal_preserves_settings_written_by_the_subprocess(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str, outcome: str
) -> None:
    import tomllib

    import server.cli.uninstall as removal

    claude, codex, _ = _cli_home(home, tmp_path, monkeypatch)
    save_fails = outcome != "success"
    clients = [client, "vscode"] if save_fails else [client]
    assert _install("--client", *clients, "--no-record-sessions") == 0
    receipt_path = home / ".loom/install-receipt.json"
    receipt_before = receipt_path.read_bytes()
    if client == "claude-code":
        body = CLAUDE_FAKE.replace(
            "servers.pop(args[2], None)", "servers.pop(args[2], None)\n    doc['editor'] = 'mine'"
        )
        binary = claude
        path = cli.claude_config_path()
    else:
        path = cli.codex_config_path()
        path.write_text(path.read_text() + '# user tip\n[user]\ncolor = "blue"\n')
        body = CODEX_FAKE.replace(
            'text = "".join(kept)', 'text = \'editor = "mine"\\n\' + "".join(kept)'
        )
        binary = codex
        path = cli.codex_config_path()
    if outcome == "both errors":
        body += "\nraise SystemExit(1)\n"
    _fake_binary(tmp_path, binary.name, body)
    if save_fails:

        def fail(*args, **kwargs):
            raise OSError("receipt publication failed")

        monkeypatch.setattr(removal, "save_receipt", fail)
    selection = ("--client", client) if save_fails else ("--all",)
    assert _uninstall(*selection) == int(save_fails)
    doc = (
        json.loads(path.read_text()) if client == "claude-code" else tomllib.loads(path.read_text())
    )
    assert doc["editor"] == "mine"
    if client == "codex":
        assert '# user tip\n[user]\ncolor = "blue"' in path.read_text()
        assert doc["user"] == {"color": "blue"}
    servers = doc.get("mcpServers" if client == "claude-code" else "mcp_servers", {})
    if save_fails:
        assert servers["loom"]["url"].startswith("https://loom.test")
        assert receipt_path.read_bytes() == receipt_before
    else:
        assert "loom" not in servers
        assert not receipt_path.exists()


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_cli_removal_receipt_failure_restores_both_named_entries(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    import tomllib

    import server.cli.uninstall as removal

    _cli_home(home, tmp_path, monkeypatch)
    for name in ("first", "second"):
        assert _install("--client", client, "--name", name, "--no-record-sessions") == 0
    assert _install("--client", "vscode", "--no-hook") == 0
    if client == "claude-code":
        path = cli.claude_config_path()
        parse, key = json.loads, "mcpServers"
    else:
        path = cli.codex_config_path()
        parse, key = tomllib.loads, "mcp_servers"
        path.write_text(path.read_text() + "\n# my note\n")
    registrations = parse(path.read_text())[key]

    def fail(*args, **kwargs):
        raise OSError("receipt publication failed")

    monkeypatch.setattr(removal, "save_receipt", fail)
    assert _uninstall("--client", client) == 1
    assert parse(path.read_text())[key] == registrations
    if client == "codex":
        assert "# my note" in path.read_text()


def test_cli_removal_refuses_stale_plan_for_settings(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, _, _ = _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "claude-code", "--no-hook", "--no-record-sessions") == 0
    path = home / ".claude/settings.json"
    original = json.loads(path.read_text())
    body = CLAUDE_FAKE.replace(
        "servers.pop(args[2], None)",
        "servers.pop(args[2], None)\n"
        "    settings = home / '.claude/settings.json'\n"
        "    config = json.loads(settings.read_text())\n"
        "    config['editor'] = 'mine'\n"
        "    settings.write_text(json.dumps(config))",
    )
    _fake_binary(tmp_path, claude.name, body)

    assert _uninstall("--client", "claude-code") == 1
    assert json.loads(path.read_text()) == {**original, "editor": "mine"}
    assert _uninstall("--client", "claude-code") == 0
    assert json.loads(path.read_text()) == {"editor": "mine"}
    assert not (home / ".loom/install-receipt.json").exists()


def test_uninstall_preserves_a_symlink_replacing_a_receipt_target(home: Path) -> None:
    assert _install("--client", "zed", "--no-hook") == 0
    path = cli.resolve_install_path("zed")
    original = path.read_bytes()
    user_file = home / "my-settings.json"
    path.rename(user_file)
    path.symlink_to(user_file)
    receipt = home / ".loom/install-receipt.json"
    before = receipt.read_bytes()
    for flags in (("--diff",), (), ("--force",)):
        assert _uninstall("--client", "zed", *flags) == 1
        assert path.is_symlink()
        assert user_file.read_bytes() == original
        assert receipt.read_bytes() == before


def test_cli_removal_rechecks_registration_before_spawning(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "claude-code", "--no-hook", "--no-record-sessions") == 0
    path = cli.claude_config_path()
    replacement = '{"mcpServers":{"loom":{"command":"mine"}}}'
    calls_before = log.read_bytes()
    which = shutil.which

    def resolve_before_edit(name: str) -> str | None:
        if name == "claude":
            path.write_text(replacement)
        return which(name)

    monkeypatch.setattr(shutil, "which", resolve_before_edit)
    assert _uninstall("--client", "claude-code") == 1
    assert path.read_text() == replacement
    assert log.read_bytes() == calls_before


def test_codex_uninstall_treats_toml_date_in_server_table_as_drift(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "codex", "--no-record-sessions") == 0
    path = cli.codex_config_path()
    contents = path.read_text().replace(
        "[mcp_servers.loom]\n", "[mcp_servers.loom]\nmine = 2000-01-01\n"
    )
    path.write_text(contents)
    assert _uninstall("--client", "codex") == 1
    assert path.read_text() == contents
    assert _uninstall("--client", "codex", "--force") == 0
    assert not path.exists()


@pytest.mark.parametrize("client", ["claude-code", "codex"])
@pytest.mark.parametrize("result", ["invalid", "non-utf8", "changed"])
@pytest.mark.parametrize("force", [False, True])
def test_cli_removal_refuses_unreadable_or_changed_post_subprocess_state(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: str,
    result: str,
    force: bool,
) -> None:
    claude, codex, _ = _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", client, "--no-record-sessions") == 0
    path = cli.claude_config_path() if client == "claude-code" else cli.codex_config_path()
    original = path.read_bytes()
    if result == "changed":
        contents = original.replace(b"https://loom.test", b"https://user.test")
    else:
        contents = b"{invalid" if result == "invalid" else b"\xff"
    binary = claude if client == "claude-code" else codex
    _fake_binary(
        tmp_path,
        binary.name,
        f"from pathlib import Path\nPath({str(path)!r}).write_bytes({contents!r})\n",
    )
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert _uninstall("--all", *(["--force"] if force else [])) == 1
    assert path.read_bytes() == contents
    assert json.loads(receipt_path.read_text()) == receipt
    path.write_bytes(original)
    # A successful no-op removal still uses the direct editor for the unchanged target.
    _fake_binary(tmp_path, binary.name, "raise SystemExit(0)\n")
    assert _uninstall("--all") == 0
    assert not path.exists()
    assert not receipt_path.exists()


@pytest.mark.parametrize("position", ["leading", "trailing", "between-tables"])
@pytest.mark.parametrize("available", [False, True])
def test_codex_removal_preserves_comment_only_user_text(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, position: str, available: bool
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "codex", "--no-record-sessions") == 0
    path = cli.codex_config_path()
    comment = "# user tip\n"
    text = path.read_text()
    unrelated = '[user]\ncolor = "blue"\n' if position == "between-tables" else ""
    path.write_text(comment + text if position == "leading" else text + comment + unrelated)
    if not available:
        monkeypatch.setattr(shutil, "which", lambda name: None)
    before = _complete_snapshot(home)
    assert _uninstall("--all", "--diff") == 0
    assert _complete_snapshot(home) == before
    assert _uninstall("--all") == 0
    assert path.read_text().strip() == (comment + unrelated).strip()
    assert not (home / ".loom/install-receipt.json").exists()


@pytest.mark.parametrize("section", ["owned", "user", "inside-comment", "before-value-comment"])
def test_claude_removal_prunes_only_empty_owned_sections(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, section: str
) -> None:
    from server.cli.jsonc_edit import load_object

    claude, _, _ = _cli_home(home, tmp_path, monkeypatch)
    path = cli.claude_config_path()
    initial: dict[str, object] = {"editor": "before"}
    if section == "user":
        initial["mcpServers"] = {}
    path.write_text(json.dumps(initial))
    assert _install("--client", "claude-code", "--no-record-sessions") == 0
    comment = "/* user tip */"
    if section.endswith("comment"):
        text = path.read_text()
        opening = '"mcpServers": {'
        decorated = (
            opening + comment if section == "inside-comment" else '"mcpServers": ' + comment + " {"
        )
        path.write_text(text.replace(opening, decorated))
    body = CLAUDE_FAKE.replace(
        "json.loads(path.read_text())",
        "json.loads(path.read_text().replace('/* user tip */', ''))",
    ).replace(
        "servers.pop(args[2], None)", "servers.pop(args[2], None)\n    doc['editor'] = 'mine'"
    )
    if section.endswith("comment"):
        empty = '"mcpServers": {}'
        decorated = (
            '"mcpServers": {/* user tip */}'
            if section == "inside-comment"
            else '"mcpServers": /* user tip */ {}'
        )
        body += f"\npath.write_text(path.read_text().replace({empty!r}, {decorated!r}))\n"
    _fake_binary(tmp_path, claude.name, body)
    import server.cli.uninstall as removal

    previews = []
    with monkeypatch.context() as patch:
        patch.setattr(removal, "_print_preview", previews.append)
        before = _complete_snapshot(home)
        assert _uninstall("--all", "--diff") == 0
        assert _complete_snapshot(home) == before
    planned = next(change.after for change in previews[0].files if change.path == path)
    assert planned is not None
    expected: dict[str, object] = {"editor": "before"}
    if section != "owned":
        expected["mcpServers"] = {}
    assert load_object(planned) == expected
    if section.endswith("comment"):
        assert comment in planned
    assert _uninstall("--all") == 0
    expected["editor"] = "mine"
    assert load_object(path.read_text()) == expected
    if section.endswith("comment"):
        assert comment in path.read_text()
    assert not (home / ".loom/install-receipt.json").exists()


@pytest.mark.parametrize("failure", ["drift", "write", "unlink"])
def test_shared_cleanup_retains_only_outstanding_config_ownership(
    home: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import server.cli.uninstall as removal

    assert _install("--client", "cursor", "--no-record-sessions") == 0
    config = home / ".loom/config.json"
    if failure == "drift":
        doc = json.loads(config.read_text())
        doc["url"] = "https://user.test"
        config.write_text(json.dumps(doc))
    elif failure == "write":
        doc = json.loads(config.read_text())
        doc["mine"] = True
        config.write_text(json.dumps(doc))
    original_write, original_unlink = removal.write_private, Path.unlink

    def refuse_write(target, *args, **kwargs):
        if target == config:
            raise PermissionError("shared config write refused")
        return original_write(target, *args, **kwargs)

    def refuse_unlink(target, *args, **kwargs):
        if target == config:
            raise PermissionError("shared config removal refused")
        return original_unlink(target, *args, **kwargs)

    receipt_path = home / ".loom/install-receipt.json"
    planned = []
    with monkeypatch.context() as patch:
        if failure == "drift":
            patch.setattr(removal, "_print_preview", planned.append)
            before = _complete_snapshot(home)
            assert _uninstall("--all", "--diff") == 1
            assert _complete_snapshot(home) == before
        elif failure == "write":
            patch.setattr(removal, "write_private", refuse_write)
        else:
            patch.setattr(Path, "unlink", refuse_unlink)
        assert _uninstall("--all") == 1
    receipt = json.loads(receipt_path.read_text())
    changes = receipt["installs"]["cursor"]["changes"]
    assert changes and all(change["kind"] == "config_key" for change in changes)
    assert {c["key"] for c in changes} == set(json.loads(config.read_text())) - {"mine"}
    if failure == "drift":
        assert {c["key"] for c in changes} == {"url"}
        expected = next(change.after for change in planned[0].files if change.path == receipt_path)
        assert json.loads(expected) == receipt
    path = cli.resolve_install_path("cursor")
    assert not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    user_entry = '{"mcpServers":{"loom":{"command":"mine"}}}'
    path.write_text(user_entry)
    before = _complete_snapshot(home)
    assert _install("--client", "cursor", "--no-hook") == 1
    assert _complete_snapshot(home) == before
    assert _uninstall("--all", "--force") == 0
    assert path.read_text() == user_entry
    assert not receipt_path.exists()
    assert not config.exists() or json.loads(config.read_text()) == {"mine": True}


def test_shared_cleanup_failure_transfers_only_config_to_a_remaining_owner(
    home: Path,
) -> None:
    assert _install("--client", "cursor", "vscode", "--no-record-sessions") == 0
    config = home / ".loom/config.json"
    doc = json.loads(config.read_text())
    doc["url"] = "https://user.test"
    config.write_text(json.dumps(doc))
    assert _uninstall("--client", "cursor", "--purge-config") == 1
    receipt_path = home / ".loom/install-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    assert set(receipt["installs"]) == {"vscode"}
    changes = receipt["installs"]["vscode"]["changes"]
    assert {c["kind"] for c in changes} == {"mcp_entry", "config_key"}
    assert {c["key"] for c in changes if c["kind"] == "config_key"} == {"url"}
    assert all(c["path"] != str(cli.resolve_install_path("cursor")) for c in changes)
    assert _uninstall("--all", "--force") == 0
    assert not receipt_path.exists()


@pytest.mark.parametrize("phase", ["hook", "resource", "write"])
def test_partial_removal_releases_removed_mcp_ownership(
    home: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    import server.cli.uninstall as removal
    from server.cli.install_receipt import load_receipt

    assert _install("--client", "cursor", "--record-sessions") == 0
    hook_path = hooks.hook_config("cursor")
    if phase == "hook":
        doc = json.loads(hook_path.read_text())
        next(iter(doc["hooks"].values()))[0]["command"] += " changed"
        hook_path.write_text(json.dumps(doc))
    elif phase == "resource":
        wrapper = next(hooks.bundles_dir().rglob(hooks._WRAPPER))
        wrapper.write_text(wrapper.read_text() + "\n# changed\n")
    else:
        wrapper = next(hooks.bundles_dir().rglob(hooks._WRAPPER))
        original = Path.unlink

        def fail(path, **kwargs):
            if path == wrapper:
                raise OSError("unlink failed")
            return original(path, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail)
    previews = []
    if phase != "write":
        monkeypatch.setattr(removal, "_print_preview", previews.append)
        before = _complete_snapshot(home)
        assert _uninstall("--client", "cursor", "--diff") == 1
        assert _complete_snapshot(home) == before
    assert _uninstall("--client", "cursor") == 1
    if previews:
        planned = next(f.after for f in previews[0].files if f.path.name == "install-receipt.json")
        assert json.loads(planned) == load_receipt()
    path = cli.resolve_install_path("cursor")
    assert not path.exists()
    assert all(c["kind"] != "mcp_entry" for c in load_receipt()["installs"]["cursor"]["changes"])
    path.parent.mkdir(parents=True, exist_ok=True)
    replacement = '{"mcpServers":{"loom":{"command":"mine"}}}'
    path.write_text(replacement)
    assert _install("--client", "cursor", "--no-hook", "--no-record-sessions") == 1
    assert path.read_text() == replacement


@pytest.mark.parametrize("upgrade", [False, True])
def test_capture_disable_releases_wrapper_ownership(
    home: Path, monkeypatch: pytest.MonkeyPatch, upgrade: bool
) -> None:
    from server.cli.install_receipt import load_receipt

    for name in ("one", "two"):
        assert _install("--client", "cursor", "--name", name, "--record-sessions") == 0
    wrapper = next(hooks.bundles_dir().rglob(hooks._WRAPPER))
    if upgrade:
        monkeypatch.setattr(hooks, "bundle_version", lambda: "9.9.9")
    args = _parsed(["--client", "cursor", "--name", "two", "--no-record-sessions", "--diff"])
    before = _complete_snapshot(home)
    assert cli._cmd_install(args) == 0
    assert _complete_snapshot(home) == before
    planned = next(
        f.after for f in args._install_plan[0].files if f.path.name == "install-receipt.json"
    )
    assert _install("--client", "cursor", "--name", "two", "--no-record-sessions") == 0
    assert json.loads(planned) == load_receipt()
    assert not wrapper.exists()
    assert all(
        c["kind"] != "capture_wrapper"
        and not (c["kind"] == "hook_entry" and c["role"] == "capture")
        for entry in load_receipt()["installs"].values()
        for c in entry["changes"]
    )
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text("#!/bin/sh\necho mine\n")
    assert _install("--client", "cursor", "--name", "two", "--record-sessions") == (
        0 if upgrade else 1
    )
    assert wrapper.read_text() == "#!/bin/sh\necho mine\n"


@pytest.mark.parametrize("preview", [[], ["--dry-run"], ["--diff"]])
@pytest.mark.parametrize("alias", [False, True])
@pytest.mark.parametrize(
    "selection", [["--client", "zed"], ["--client", "codex", "--name", "missing"]]
)
def test_unmatched_purge_preserves_config_and_receipt(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preview, alias, selection
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "codex", "--no-record-sessions") == 0
    before = _snapshot(home)
    flags = [*selection, "--purge-config", *preview]
    assert (_install("--remove", *flags) if alias else _uninstall(*flags)) == 0
    assert _snapshot(home) == before


def test_dotted_codex_registration_cannot_be_partially_removed(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tomllib

    _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "codex", "--no-record-sessions") == 0
    monkeypatch.setattr(shutil, "which", lambda name: None)
    path = cli.codex_config_path()
    before = path.read_text()
    dotted = (
        before.replace("[mcp_servers.loom]", "[mcp_servers]")
        .replace("url = ", "loom.url = ", 1)
        .replace("bearer_token_env_var = ", "loom.bearer_token_env_var = ", 1)
    )
    assert tomllib.loads(dotted) == tomllib.loads(before)
    path.write_text(dotted)
    receipt = (home / ".loom/install-receipt.json").read_bytes()
    assert _uninstall("--client", "codex") == 1
    assert path.read_text() == dotted
    assert (home / ".loom/install-receipt.json").read_bytes() == receipt


def test_unchanged_gemini_sibling_does_not_block_removal(home: Path) -> None:
    path = hooks.hook_config("gemini")
    path.parent.mkdir(parents=True)
    mine = {"hooks": [{"type": "command", "command": "echo mine"}]}
    path.write_text(json.dumps({"hooks": {"SessionEnd": [mine]}}))
    assert _install("--client", "gemini", "--no-record-sessions") == 0
    assert _uninstall("--client", "gemini") == 0
    assert json.loads(path.read_text()) == {"hooks": {"SessionEnd": [mine]}}


@pytest.mark.parametrize("value", [[], None, "mine"])
@pytest.mark.parametrize("preview", [False, True])
def test_malformed_parent_does_not_block_independent_client(home: Path, value, preview) -> None:
    path = cli.claude_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    original = json.dumps({"mcpServers": value})
    path.write_text(original)
    flags = ["--diff"] if preview else []
    assert (
        _install("--client", "claude-code", "vscode", "--no-hook", "--no-record-sessions", *flags)
        == 1
    )
    assert path.read_text() == original
    assert cli.resolve_install_path("vscode").exists() is not preview
    assert not cli.claude_settings_path().exists()


def test_receipt_save_failure_rolls_back_fresh_install(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.cli.install_receipt as receipts

    before = _snapshot(home)
    with monkeypatch.context() as patch:

        def fail(*args, **kwargs):
            raise OSError("receipt publication failed")

        patch.setattr(receipts, "save_receipt", fail)
        assert _install("--client", "vscode", "--no-hook") == 1
    assert _snapshot(home) == before
    assert _install("--client", "vscode", "--no-hook") == 0
    assert _uninstall("--client", "vscode") == 0
    assert _snapshot(home) == before


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("prefix", ["", "\n  "])
def test_removal_preserves_comment_before_trailing_comma(newline: str, prefix: str) -> None:
    from server.cli.jsonc_edit import load_object, remove_nested_key

    text = ('{"mcpServers": {' + prefix + '"loom": {} /* keep this */ ,\n}}').replace("\n", newline)
    result, _ = remove_nested_key(text, ("mcpServers",), "loom")
    assert "/* keep this */" in result
    assert load_object(result) == {"mcpServers": {}}


@pytest.mark.parametrize("concurrent_edit", [False, True])
def test_receipt_save_failure_preserves_prior_receipt_and_newer_edits(
    home: Path, monkeypatch: pytest.MonkeyPatch, concurrent_edit: bool
) -> None:
    import server.cli.install_receipt as receipts

    assert _install("--client", "vscode", "--no-hook") == 0
    before = _snapshot(home)
    path = cli.resolve_install_path("vscode")
    mine = '{"servers":{"loom":{"command":"mine"}}}'

    def fail(*args, **kwargs):
        if concurrent_edit:
            path.write_text(mine)
        raise OSError("receipt publication failed")

    monkeypatch.setattr(receipts, "save_receipt", fail)
    assert _install("--client", "vscode", "--no-hook", token="rotated-token") == 1
    if concurrent_edit:
        before[str(path.relative_to(home))] = mine.encode()
    assert _snapshot(home) == before


def test_hook_limits_follow_config_override_and_receipt(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli.install_receipt import load_receipt

    config = home / "profile" / "config.json"
    monkeypatch.setenv("LOOM_CONFIG_FILE", str(config))
    flags = [
        "--client",
        "vscode",
        "--no-hook",
        "--shunt-max-lines",
        "123",
        "--shunt-read-cap",
        "456",
    ]
    args = _parsed([*flags, "--diff"])
    assert cli._cmd_install(args) == 0
    assert not config.exists()
    assert _install(*flags) == 0
    assert json.loads(config.read_text()) == {"shunt_max_lines": 123, "shunt_read_cap": 456}
    changes = load_receipt()["installs"]["vscode"]["changes"]
    assert {c["key"] for c in changes if c["kind"] == "config_key"} == {
        "shunt_max_lines",
        "shunt_read_cap",
    }
    assert _uninstall("--client", "vscode") == 0
    assert not config.exists()


def test_unreadable_hook_limits_config_prevents_unrecorded_client_writes(home: Path) -> None:
    config = cli.loom_config_path()
    config.parent.mkdir(parents=True)
    config.write_text("{invalid")
    before = _complete_snapshot(home)
    assert _install("--client", "vscode", "--no-hook", "--shunt-max-lines", "123") == 1
    assert _complete_snapshot(home) == before


def test_receipt_save_failure_keeps_unselected_client_edits(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.cli.install_receipt as receipts

    codex = cli.codex_config_path()
    codex.parent.mkdir(parents=True)
    codex.write_text('theme = "old"\n')
    original = cli._perform_install

    def perform(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs.get("preview") is None and not args[0].dry_run:
            codex.write_text('theme = "new"\n')
        return result

    monkeypatch.setattr(cli, "_perform_install", perform)

    def fail(*args, **kwargs):
        raise OSError("receipt publication failed")

    monkeypatch.setattr(receipts, "save_receipt", fail)
    assert _install("--client", "vscode", "--no-hook") == 1
    assert codex.read_text() == 'theme = "new"\n'


def test_receipt_save_failure_restores_capture_wrapper_mode(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.cli.install_receipt as receipts

    assert _install("--client", "cursor", "--record-sessions") == 0
    wrapper = hooks.bundles_dir() / hooks.bundle_version() / hooks._WRAPPER
    original_mode = stat.S_IMODE(wrapper.stat().st_mode)
    original = wrapper.read_bytes()
    assert original_mode == 0o700

    def fail(*args, **kwargs):
        raise OSError("receipt publication failed")

    monkeypatch.setattr(receipts, "save_receipt", fail)
    assert _install("--client", "cursor", "--no-record-sessions") == 1
    assert wrapper.read_bytes() == original
    assert stat.S_IMODE(wrapper.stat().st_mode) == original_mode


def test_receipt_save_failure_keeps_the_old_bundle_files(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.cli.install_receipt as receipts

    assert _install("--client", "copilot") == 0
    old = hooks.bundles_dir() / hooks.bundle_version()
    shunt = old / "hooks" / "loom-code-shunt.mjs"
    hook_path = home / ".copilot" / "hooks" / "loom-code-hook.json"
    original_hooks = hook_path.read_bytes()
    assert shunt.is_file()

    monkeypatch.setattr(hooks, "bundle_version", lambda: "9.9.9")

    def fail(*args, **kwargs):
        raise OSError("receipt publication failed")

    monkeypatch.setattr(receipts, "save_receipt", fail)
    assert _install("--client", "copilot") == 1
    assert hook_path.read_bytes() == original_hooks
    assert shunt.is_file()


def test_uninstall_receipt_save_failure_rolls_back_and_refuses_replacements(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.cli.uninstall as removal

    assert _install("--client", "zed", "vscode", "--no-hook") == 0
    zed = cli.resolve_install_path("zed")
    original = zed.read_bytes()
    real_save = removal.save_receipt
    attempts = []

    def fail_once(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("receipt publication failed")
        return real_save(*args, **kwargs)

    monkeypatch.setattr(removal, "save_receipt", fail_once)
    assert _uninstall("--client", "zed") == 1
    assert zed.read_bytes() == original

    mine = '{"context_servers":{"loom":{"command":"mine"}}}'
    zed.write_text(mine)
    assert _install("--client", "zed", "--no-hook") == 1
    assert zed.read_text() == mine


def test_uninstall_cleans_shared_keys_from_every_config_file(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first = home / "one" / "config.json"
    second = home / "two" / "config.json"
    monkeypatch.setenv("LOOM_CONFIG_FILE", str(first))
    assert _install("--client", "vscode", "--no-hook", "--shunt-max-lines", "123") == 0
    monkeypatch.setenv("LOOM_CONFIG_FILE", str(second))
    assert _install("--client", "zed", "--no-hook", "--shunt-max-lines", "456") == 0
    assert first.is_file() and second.is_file()
    capsys.readouterr()
    assert _uninstall("--all", "--diff") == 0
    preview = capsys.readouterr().out
    assert str(first) in preview and str(second) in preview
    assert _uninstall("--all") == 0
    assert not first.exists() and not second.exists()
    assert not (home / ".loom/install-receipt.json").exists()


def test_install_preview_keeps_shunt_limits_before_hook_config_write(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    flags = [
        "--client",
        "cursor",
        "--shunt-max-lines",
        "123",
        "--shunt-read-cap",
        "456",
        "--no-record-sessions",
    ]
    assert _install(*flags, "--diff") == 0
    out = capsys.readouterr().out
    assert '+  "shunt_max_lines": 123' in out
    assert '+  "shunt_read_cap": 456' in out
    assert '+  "url": "https://loom.test"' in out
    assert not (home / ".loom/config.json").exists()
    assert _install(*flags) == 0
    doc = json.loads((home / ".loom/config.json").read_text())
    assert doc == {
        "shunt_max_lines": 123,
        "shunt_read_cap": 456,
        "url": "https://loom.test",
        "token": TOKEN,
    }


def test_record_sessions_answer_is_refused_when_state_changed_while_prompting(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = home / ".loom" / "config.json"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    asked = []

    def answer(prompt):
        asked.append(prompt)
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"record_sessions": True}))
        return "n"

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(cli, "_install_codex_mcp", lambda **kwargs: True)
    assert _install("--client", "codex") == 1
    assert asked
    assert json.loads(config.read_text()) == {"record_sessions": True}


def test_cursor_capture_answer_is_refused_when_state_changed_while_prompting(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    asked = []

    def answer(prompt):
        asked.append(prompt)
        monkeypatch.setattr(hooks, "cursor_capture_installed", lambda: True)
        return "n"

    monkeypatch.setattr("builtins.input", answer)
    assert _install("--client", "cursor") == 1
    assert asked


def test_explicit_record_sessions_flag_is_not_refused_when_state_changes(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = home / ".loom" / "config.json"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    prepare = cli._install_decisions

    def select(*args, **kwargs):
        prepare(*args, **kwargs)
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"record_sessions": True}))

    monkeypatch.setattr(cli, "_install_decisions", select)
    monkeypatch.setattr(cli, "_install_codex_mcp", lambda **kwargs: True)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail(prompt))
    assert _install("--client", "codex", "--record-sessions") == 0
    assert json.loads(config.read_text())["record_sessions"] is True


def test_receipt_keeps_fingerprint_of_mcp_entry_installer_wrote(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = cli.resolve_install_path("zed")
    perform_install = cli._perform_install
    edited = {"context_servers": {"loom": {"command": "mine"}}}

    def edit_after_install(args, **kwargs):
        result = perform_install(args, **kwargs)
        if not args.dry_run:
            path.write_text(json.dumps(edited))
        return result

    monkeypatch.setattr(cli, "_perform_install", edit_after_install)
    assert _install("--client", "zed", "--no-hook") == 0
    assert _uninstall("--client", "zed") == 1
    assert json.loads(path.read_text()) == edited


@pytest.mark.parametrize("resource", ["plugin", "wrapper", "hook", "capture-hook"])
def test_reinstall_preserves_drifted_hook_resource(home: Path, resource: str) -> None:
    client = "opencode" if resource == "plugin" else "cursor"
    args = ("--client", client)
    assert _install(*args, "--record-sessions") == 0
    path = hooks.hook_config(client)
    if resource == "plugin":
        path.write_text("// user plugin\n")
    elif resource == "wrapper":
        path = hooks._wrappers(path.read_text())[0]
        path.write_text("#!/bin/sh\n# user wrapper\n")
    else:
        doc = json.loads(path.read_text())
        event = "preToolUse" if resource == "hook" else "sessionEnd"
        commands = doc["hooks"][event]
        index = 0 if resource == "hook" else -1
        commands[index]["command"] += " --mine"
        path.write_text(json.dumps(doc))
    before = _complete_snapshot(home)
    flag = "--no-record-sessions" if resource == "capture-hook" else "--record-sessions"
    assert _install(*args, flag) == 1
    assert _complete_snapshot(home) == before


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_unconfirmed_cli_install_rolls_back_registration(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    claude, codex, _ = _cli_home(home, tmp_path, monkeypatch)
    if client == "claude-code":
        path = cli.claude_config_path()
        bad = CLAUDE_FAKE.replace(
            "name, url = args[4], args[5]",
            'name, url = args[4], args[5] + "/"\n    doc["editor"] = "mine"',
        )
        binary, good = claude, CLAUDE_FAKE
    else:
        path = cli.codex_config_path()
        bad = CODEX_FAKE.replace(
            "    text += f'[mcp_servers.",
            '    url += "/"\n    text += \'editor = "mine"\\n\'\n    text += f\'[mcp_servers.',
        )
        binary, good = codex, CODEX_FAKE
    _fake_binary(tmp_path, binary.name, bad)
    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 1
    assert "editor" in path.read_text()
    assert "loom.test" not in path.read_text()
    _fake_binary(tmp_path, binary.name, good)
    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 0


@pytest.mark.parametrize(
    ("confirmed", "keep_dotted"), [(True, False), (False, False), (False, True)]
)
def test_live_codex_can_replace_owned_dotted_mcp_url(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmed: bool, keep_dotted: bool
) -> None:
    import tomllib

    _cli_home(home, tmp_path, monkeypatch)
    args = ("--client", "codex", "--no-record-sessions")
    assert _install(*args) == 0
    path = cli.codex_config_path()
    original = path.read_text()
    path.write_text(
        original.replace("[mcp_servers.loom]\nurl", "[mcp_servers]\nloom.url").replace(
            "\nbearer_token_env_var", "\nloom.bearer_token_env_var"
        )
    )
    before = path.read_text()
    assert _install(*args, "--diff", server_url="https://other.test") == 1
    assert path.read_text() == before

    def replace_registration(argv: list[str], client: str) -> int:
        assert client == "codex"
        url = argv[argv.index("--url") + 1]
        old_url = original.split('url = "')[1].split('"')[0]
        if not confirmed:
            url += "/"
        config = before if keep_dotted else original
        path.write_text('editor = "mine"\n' + config.replace(old_url, url))
        return 0

    monkeypatch.setattr(cli, "_run_registration", replace_registration)
    assert _install(*args, server_url="https://other.test") == (0 if confirmed else 1)
    doc = tomllib.loads(path.read_text())
    assert doc["editor"] == "mine"
    if confirmed:
        assert doc["mcp_servers"]["loom"]["url"].startswith("https://other.test/")
    else:
        assert doc["mcp_servers"]["loom"] == tomllib.loads(original)["mcp_servers"]["loom"]
        if keep_dotted:
            assert path.read_text() == 'editor = "mine"\n' + before


@pytest.mark.parametrize("initial", [True, False])
def test_codex_dotted_rollback_preserves_other_keys_when_fields_change(
    tmp_path: Path, initial: bool
) -> None:
    import tomllib

    path = tmp_path / "config.toml"
    server = (
        'mcp_servers.loom.url = "https://old.test/mcp"\n'
        'mcp_servers.loom.bearer_token_env_var = "LOOM_API_KEY"\n'
    )
    before = (server + 'editor = "old"\n').encode() if initial else None
    after = b'mcp_servers.loom.url = "https://new.test/mcp/"\neditor = "mine"\n'
    path.write_bytes(after)

    cli._undo_cli_registration("codex", path, "loom", before, after)

    restored = path.read_text()
    assert 'editor = "mine"\n' in restored
    expected = (server if initial else "") + 'editor = "mine"\n'
    assert tomllib.loads(restored) == tomllib.loads(expected)
    assert "[mcp_servers.loom]" not in restored


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_install_receipt_failure_keeps_settings_written_by_cli(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    import server.cli.install_receipt as receipts

    claude, codex, _ = _cli_home(home, tmp_path, monkeypatch)
    if client == "claude-code":
        path = cli.claude_config_path()
        body = CLAUDE_FAKE.replace(
            "    servers[name] =", '    doc["editor"] = "mine"\n    servers[name] ='
        )
        _fake_binary(tmp_path, claude.name, body)
    else:
        path = cli.codex_config_path()
        body = CODEX_FAKE.replace(
            "    text += f'[mcp_servers.",
            "    text += 'editor = \"mine\"\\n'\n    text += f'[mcp_servers.",
        )
        _fake_binary(tmp_path, codex.name, body)

    def fail(*args, **kwargs):
        raise OSError("receipt publication failed")

    monkeypatch.setattr(receipts, "save_receipt", fail)
    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 1
    assert "editor" in path.read_text() and "loom.test" not in path.read_text()
    assert not receipts.receipt_path().exists()


def test_install_preserves_credentials_written_by_another_client(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, _, _ = _cli_home(home, tmp_path, monkeypatch)
    path = cli.claude_settings_path()
    mine = {"env": {"LOOM_API_KEY": "mine"}, "editor": "mine"}
    body = CLAUDE_FAKE + (
        f"settings = pathlib.Path({str(path)!r})\n"
        "settings.parent.mkdir(parents=True, exist_ok=True)\n"
        f"settings.write_text({json.dumps(mine)!r})\n"
    )
    _fake_binary(tmp_path, claude.name, body)
    assert _install("--client", "claude-code", "--no-hook", "--no-record-sessions") == 1
    assert json.loads(path.read_text()) == mine


def test_install_refuses_unowned_codex_table_with_toml_date(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.codex_config_path()
    path.parent.mkdir()
    existing = '[mcp_servers.loom]\nurl = "https://mine.test"\ncreated = 2025-01-01\n'
    path.write_text(existing)
    assert _install("--client", "codex", "--no-record-sessions") == 1
    assert path.read_text() == existing
    assert not log.exists()


@pytest.mark.parametrize("flags", [[], ["--diff"]])
def test_install_preserves_symlinked_client_config(home: Path, flags: list[str]) -> None:
    path = cli.resolve_install_path("zed")
    path.parent.mkdir(parents=True)
    target = home / "user-settings.json"
    target.write_text("{}")
    path.symlink_to(target)
    assert _install("--client", "zed", "--no-hook", *flags) == 1
    assert path.is_symlink()
    assert target.read_text() == "{}"
    assert not (home / ".loom/install-receipt.json").exists()


def test_install_rolls_back_codex_table_with_unrecordable_value(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, codex, _ = _cli_home(home, tmp_path, monkeypatch)
    body = CODEX_FAKE.replace(
        "path.write_text(text)", 'path.write_text(text + "created = 2025-01-01\\n")'
    )
    _fake_binary(tmp_path, codex.name, body)
    assert _install("--client", "codex", "--no-record-sessions") == 1
    assert not cli.codex_config_path().exists()
    receipt = json.loads((home / ".loom/install-receipt.json").read_text())
    assert all(change["kind"] == "config_key" for change in receipt["installs"]["codex"]["changes"])


def test_claude_jsonc_preview_and_receipt_use_the_same_config(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli.jsonc_edit import upsert_nested_key

    claude, _, log = _cli_home(home, tmp_path, monkeypatch)
    path = cli.claude_config_path()
    initial = '{ // keep editor note\n "mcpServers": {},\n}\n'
    path.write_text(initial)
    body = CLAUDE_FAKE.replace(
        "import json, os, pathlib, sys",
        "import json, os, pathlib, sys\nfrom server.cli.jsonc_edit import load_object, upsert_nested_key",
    ).replace("json.loads(path.read_text())", "load_object(path.read_text())")
    body = body.replace(
        'path.write_text(json.dumps(doc, indent=2) + "\\n")',
        'path.write_text(upsert_nested_key(path.read_text(), ("mcpServers",), name, servers[name])[0])',
    )
    _fake_binary(tmp_path, claude.name, body)
    args = ("--client", "claude-code", "--no-hook", "--no-record-sessions")

    assert _install(*args, "--diff") == 0
    assert path.read_text() == initial
    assert not log.exists()
    assert _install(*args) == 0
    assert "// keep editor note" in path.read_text()
    receipt = json.loads((home / ".loom/install-receipt.json").read_bytes())
    changes = receipt["installs"]["claude-code"]["changes"]
    assert any(
        change["kind"] == "cli_server" and change["server_name"] == "loom" for change in changes
    )
    assert _install(*args) == 0
    other, _ = upsert_nested_key(path.read_text(), ("mcpServers",), "mine", {"command": "user"})
    path.write_text(other)
    assert _install(*args, "--name", "mine") == 1
    assert path.read_text() == other


def test_install_refuses_new_opencode_target_after_preflight(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude, _, _ = _cli_home(home, tmp_path, monkeypatch)
    path = cli.resolve_install_path("opencode")
    path.parent.mkdir(parents=True)
    planned_path = path.with_suffix(".jsonc")
    planned_path.write_text("{}")
    user_config = json.dumps({"mcp": {"servers": {"loom": {"command": "mine"}}}})
    body = CLAUDE_FAKE + f"\npathlib.Path({str(path)!r}).write_text({user_config!r})\n"
    _fake_binary(tmp_path, claude.name, body)

    assert _install("--client", "claude-code", "opencode", "--no-hook", "--no-record-sessions") == 1
    assert path.read_text() == user_config
    assert planned_path.read_text() == "{}"
    receipt = json.loads((home / ".loom/install-receipt.json").read_bytes())
    assert "opencode" not in receipt["installs"]


def test_reinstall_preserves_hook_added_in_an_unowned_event(home: Path) -> None:
    args = ("--client", "cursor", "--no-record-sessions")
    assert _install(*args) == 0
    path = hooks.hook_config("cursor")
    doc = json.loads(path.read_text())
    copied = dict(doc["hooks"]["preToolUse"][0])
    copied["command"] += " --mine"
    doc["hooks"]["postToolUse"] = [copied]
    path.write_text(json.dumps(doc))
    before = _complete_snapshot(home)

    assert _install(*args) == 1
    assert _complete_snapshot(home) == before


@pytest.mark.parametrize("edited", [True, False])
def test_tokenless_claude_reinstall_checks_removed_env_ownership(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    args = ("--client", "claude-code", "--no-hook", "--no-record-sessions")
    assert _install(*args) == 0
    path = cli.claude_settings_path()
    if edited:
        settings = json.loads(path.read_text())
        settings["env"]["LOOM_API_KEY"] = "user-edit"
        path.write_text(json.dumps(settings))
    before = _complete_snapshot(home)
    monkeypatch.setattr(cli, "resolve_token", lambda token: ("", "fixture"))
    monkeypatch.setattr(cli, "_needs_token", lambda url: "")

    assert _install(*args, token="", server_url="http://127.0.0.1:7777") == int(edited)
    if edited:
        assert _complete_snapshot(home) == before
    else:
        assert "LOOM_API_KEY" not in json.loads(path.read_text())["env"]
        receipt = json.loads((home / ".loom/install-receipt.json").read_bytes())
        assert all(
            change.get("key") != "LOOM_API_KEY"
            for change in receipt["installs"]["claude-code"]["changes"]
        )
        settings = json.loads(path.read_text())
        settings["env"]["LOOM_API_KEY"] = "user-replacement"
        path.write_text(json.dumps(settings))
        assert _uninstall("--client", "claude-code", "--force") == 0
        assert json.loads(path.read_text())["env"] == {"LOOM_API_KEY": "user-replacement"}


@pytest.mark.parametrize("flags", [(), ("--diff",)])
def test_uninstall_keeps_env_for_a_drifted_claude_registration(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "claude-code", "--no-hook", "--no-record-sessions") == 0
    path = cli.claude_config_path()
    doc = json.loads(path.read_text())
    doc["mcpServers"]["loom"]["headers"]["X-Editor"] = "mine"
    path.write_text(json.dumps(doc))
    before = _complete_snapshot(home)

    assert _uninstall("--client", "claude-code", *flags) == 1
    assert _complete_snapshot(home) == before
    assert _uninstall("--client", "claude-code", "--force") == 0
    assert not cli.claude_settings_path().exists()


@pytest.mark.parametrize("client", ["claude-code", "codex"])
def test_cli_remove_error_releases_confirmed_removal(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    import tomllib

    claude, codex, _ = _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", client, "--no-hook", "--no-record-sessions") == 0
    binary = claude if client == "claude-code" else codex
    body = CLAUDE_FAKE if client == "claude-code" else CODEX_FAKE
    path = cli.claude_config_path() if client == "claude-code" else cli.codex_config_path()
    load = json.loads if client == "claude-code" else tomllib.loads
    key = "mcpServers" if client == "claude-code" else "mcp_servers"
    _fake_binary(tmp_path, binary.name, body + "\nraise SystemExit(1)\n")

    assert _uninstall("--client", client) == 1
    assert "loom" not in load(path.read_text()).get(key, {})
    receipt = json.loads((home / ".loom/install-receipt.json").read_bytes())
    assert all(
        change["kind"] not in {"cli_server", "toml_table"}
        for change in receipt["installs"][client]["changes"]
    )

    replacement = (
        '{"mcpServers": {"loom": {"command": "mine"}}}'
        if client == "claude-code"
        else '[mcp_servers.loom]\ncommand = "mine"\n'
    )
    path.write_text(replacement)
    _fake_binary(tmp_path, binary.name, body)
    assert _uninstall("--client", client, "--force") == 0
    assert path.read_text() == replacement


@pytest.mark.parametrize("key", ["privateKey", "accessKey", "sessionKey"])
def test_phase3_redacts_camel_case_secret_keys(key: str) -> None:
    from server.cli.install_diff import redact_text, unified_diff

    for text in (
        json.dumps({key: "EXISTING-SECRET"}) + "\n",
        f'{key} = "EXISTING-SECRET"\n',
    ):
        assert "EXISTING-SECRET" not in redact_text(text)
        preview = unified_diff(Path("client.jsonc"), text, text + "\n")
        assert "EXISTING-SECRET" not in preview
        assert "<redacted>" in preview


@pytest.mark.parametrize(
    "param",
    [
        "accessToken",
        "refresh_token",
        "clientSecret",
        "sessionKey",
        "x-api-key",
        "token",
        "key",
        "auth",
    ],
)
def test_redacts_secret_query_parameters(param: str) -> None:
    from server.cli.install_diff import redact_text, unified_diff

    url = f"https://example.test/mcp?{param}=EXISTING-SECRET&toolset=coding"
    text = json.dumps({"url": url}) + "\n"
    rendered = redact_text(text)
    assert "EXISTING-SECRET" not in rendered
    assert f"{param}=<redacted>" in rendered
    assert "toolset=coding" in rendered
    preview = unified_diff(Path("client.jsonc"), text, text + "\n")
    assert "EXISTING-SECRET" not in preview


def test_reinstall_preserves_capture_hook_copied_into_owned_event(home: Path) -> None:
    args = ("--client", "cursor", "--record-sessions")
    assert _install(*args) == 0
    path = hooks.hook_config("cursor")
    doc = json.loads(path.read_text())
    capture = next(
        entry for entry in doc["hooks"]["sessionEnd"] if hooks._CAPTURE.search(entry["command"])
    )
    copied = dict(capture)
    copied["command"] += " --mine"
    doc["hooks"]["preToolUse"].append(copied)
    path.write_text(json.dumps(doc))
    before = _complete_snapshot(home)

    assert _install(*args) == 1
    assert _complete_snapshot(home) == before


@pytest.mark.parametrize("event", ["preToolUse", "sessionEnd"])
def test_reinstall_preserves_exact_duplicate_hook_copy(home: Path, event: str) -> None:
    args = ("--client", "cursor", "--record-sessions")
    assert _install(*args) == 0
    path = hooks.hook_config("cursor")
    doc = json.loads(path.read_text())
    doc["hooks"][event].append(dict(doc["hooks"][event][-1]))
    path.write_text(json.dumps(doc))
    before = _complete_snapshot(home)

    assert _install(*args) == 1
    assert _complete_snapshot(home) == before


def test_no_record_sessions_fallback_releases_capture_ownership(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.cli.install_receipt import load_receipt

    assert _install("--client", "cursor", "--record-sessions") == 0
    path = hooks.hook_config("cursor")
    doc = json.loads(path.read_text())
    capture = next(
        entry for entry in doc["hooks"]["sessionEnd"] if hooks._CAPTURE.search(entry["command"])
    )
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert _install("--client", "cursor", "--no-record-sessions") == 1
    receipt = load_receipt()
    assert all(
        not (
            change["kind"] == "hook_entry"
            and change.get("role") == "capture"
            and change.get("path") == str(path)
        )
        and change["kind"] != "capture_wrapper"
        for entry in receipt["installs"].values()
        for change in entry["changes"]
    )

    copy = {**capture, "command": capture["command"] + " --mine"}
    doc = json.loads(path.read_text())
    doc.setdefault("hooks", {}).setdefault("sessionEnd", []).append(copy)
    path.write_text(json.dumps(doc))
    assert _uninstall("--all", "--force") == 1
    remaining = json.loads(path.read_text())["hooks"]["sessionEnd"]
    assert copy in remaining


def test_failed_tokenless_claude_reinstall_keeps_old_settings_and_receipt(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    args = ("--client", "claude-code", "--no-hook", "--no-record-sessions")
    assert _install(*args) == 0
    config = cli.claude_config_path()
    settings = cli.claude_settings_path()
    receipt = home / ".loom" / "install-receipt.json"
    before = (config.read_bytes(), settings.read_bytes(), receipt.read_bytes())
    _fake_binary(tmp_path, "claude", "import sys\nraise SystemExit(1)\n")
    monkeypatch.setattr(cli, "resolve_token", lambda token: ("", "fixture"))
    monkeypatch.setattr(cli, "_needs_token", lambda url: "")

    assert _install(*args, token="", server_url="http://127.0.0.1:7777") == 1
    assert (config.read_bytes(), settings.read_bytes(), receipt.read_bytes()) == before


def test_tokenless_claude_install_refuses_key_used_by_another_server(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, log = _cli_home(home, tmp_path, monkeypatch)
    assert _install("--client", "claude-code", "--no-hook", "--no-record-sessions") == 0
    config = cli.claude_config_path()
    assert "Bearer ${LOOM_API_KEY}" in json.dumps(json.loads(config.read_text())["mcpServers"])
    before = _complete_snapshot(home)
    log_before = log.read_text()
    monkeypatch.setattr(cli, "resolve_token", lambda token: ("", "fixture"))
    monkeypatch.setattr(cli, "_needs_token", lambda url: "")

    assert (
        _install(
            "--client",
            "claude-code",
            "--name",
            "local",
            "--no-hook",
            "--no-record-sessions",
            token="",
            server_url="http://127.0.0.1:7777",
        )
        == 1
    )
    assert _complete_snapshot(home) == before
    assert log.read_text() == log_before


@pytest.mark.parametrize("flags", [(), ("--diff",)])
def test_uninstall_keeps_env_for_drifted_claude_registration_in_home_profile(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: tuple[str, ...]
) -> None:
    _cli_home(home, tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    assert _install("--client", "claude-code", "--no-hook", "--no-record-sessions") == 0
    assert cli.claude_config_path() == home / ".claude.json"
    assert cli.claude_settings_path() == home / "settings.json"
    assert (home / "settings.json").is_file()
    doc = json.loads((home / ".claude.json").read_text())
    doc["mcpServers"]["loom"]["headers"]["X-Editor"] = "mine"
    (home / ".claude.json").write_text(json.dumps(doc))
    before = _complete_snapshot(home)

    assert _uninstall("--client", "claude-code", *flags) == 1
    assert _complete_snapshot(home) == before
    assert _uninstall("--client", "claude-code", "--force") == 0
    assert not (home / "settings.json").exists()


def test_codex_dotted_triple_quoted_rollback_restores_url(tmp_path: Path) -> None:
    import tomllib

    path = tmp_path / "config.toml"
    before = (
        b'mcp_servers.loom.url = """\n'
        b'https://old.test/mcp"""\n'
        b'mcp_servers.loom.bearer_token_env_var = "LOOM_API_KEY"\n'
        b'editor = "old"\n'
    )
    after = b'mcp_servers.loom.url = """\nhttps://new.test/mcp/"""\neditor = "mine"\n'
    path.write_bytes(after)
    cli._undo_cli_registration("codex", path, "loom", before, after)

    restored = path.read_text()
    assert "https://new.test" not in restored
    assert tomllib.loads(restored) == {
        "mcp_servers": {
            "loom": {
                "url": "https://old.test/mcp",
                "bearer_token_env_var": "LOOM_API_KEY",
            }
        },
        "editor": "mine",
    }
