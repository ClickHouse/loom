"""The local, secret-free install receipt: `~/.loom/install-receipt.json`.

Every `loom install` records the exact config entries, env keys, hook entries and
CLI-managed servers it wrote, with SHA-256 fingerprints instead of values. The
receipt powers receipt-driven `loom uninstall` and drift warnings; `--diff`
redaction lives in `server.cli.install_diff`.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from server import __version__
from server.cli._paths import watch_writes, write_private
from server.cli.install_diff import InstallPreview

RECEIPT_VERSION = 1
RECEIPT_NAME = "install-receipt.json"


class ReceiptError(Exception):
    """The receipt file exists but is not a usable receipt."""


def receipt_path(home: Path | None = None) -> Path:
    base = home if home is not None else Path(os.path.expanduser("~"))
    return base.expanduser().absolute() / ".loom" / RECEIPT_NAME


def empty_receipt() -> dict[str, Any]:
    return {"version": RECEIPT_VERSION, "installs": {}}


def _receipt_invalid(location: str, detail: str) -> NoReturn:
    raise ReceiptError(f"{location}: {detail}; repair the receipt before installing or removing")


def _absolute_receipt_path(value: Any, location: str) -> None:
    if not isinstance(value, str) or not value or "\x00" in value:
        _receipt_invalid(location, "expected an absolute path")
    if not Path(value).is_absolute():
        _receipt_invalid(
            location,
            "relative receipt path is ambiguous; recover the original installation directory "
            "and replace it with the verified absolute path",
        )


def _string_list(value: Any, location: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        _receipt_invalid(location, "expected a list of strings")


def _validate_change_lists(change: dict[str, Any], location: str) -> None:
    for field in (
        "key_path",
        "table_parts",
        "created_dirs",
        "nested_fingerprints",
        "command_fingerprints",
        "other_fingerprints",
        "nested_other_fingerprints",
        "metadata_fingerprints",
    ):
        if field in change:
            _string_list(change[field], f"{location}.{field}")
    for directory in change.get("created_dirs", []):
        _absolute_receipt_path(directory, f"{location}.created_dirs")
        if Path(directory) not in Path(change["path"]).parents:
            _receipt_invalid(location, "created directory must be an ancestor of its file")
    sections = change.get("created_sections", [])
    if not isinstance(sections, list):
        _receipt_invalid(location, "created_sections must be a list of key paths")
    for section in sections:
        _string_list(section, f"{location}.created_sections")
        if not section:
            _receipt_invalid(location, "created section must not be empty")


def _validate_change(change: Any, location: str) -> None:
    fields = {
        "mcp_entry": ("key_path", "name"),
        "config_key": ("key_path", "key"),
        "env_key": ("key_path", "key"),
        "cli_server": ("cli", "server_name", "scope", "installed"),
        "toml_table": ("table",),
        "hook_entry": ("event", "role"),
        "capture_wrapper": (),
        "plugin_file": (),
        "bundle_file": (),
        "bundle": ("version",),
    }
    if not isinstance(change, dict) or not isinstance(change.get("kind"), str):
        _receipt_invalid(location, "expected a change object with a kind")
    kind = change["kind"]
    if kind not in fields:
        _receipt_invalid(location, "unsupported change kind")
    _absolute_receipt_path(change.get("path"), f"{location}.path")
    for field in fields[kind]:
        value = change.get(field)
        valid = (
            type(value) is bool if field == "installed" else isinstance(value, str) and bool(value)
        )
        if field == "key_path":
            valid = isinstance(value, list) and bool(value)
        if not valid:
            _receipt_invalid(f"{location}.{field}", "missing or invalid required field")
    for flag in (
        "file_created",
        "previous_present",
        "hooks_present",
        "event_present",
        "version_created",
    ):
        if flag in change and type(change[flag]) is not bool:
            _receipt_invalid(f"{location}.{flag}", "expected a boolean")
    if kind == "cli_server" and (
        change["cli"] not in ("claude", "codex") or change["scope"] != "user"
    ):
        _receipt_invalid(location, "unsupported CLI or scope")
    if kind == "hook_entry" and change["role"] not in ("code", "capture"):
        _receipt_invalid(location, "unsupported hook role")
    if kind != "bundle":
        _validate_fingerprint(change.get("fingerprint"), f"{location}.fingerprint")
    _validate_change_lists(change, location)
    _validate_hook_fingerprints(change, location)


def _validate_fingerprint(value: Any, location: str) -> None:
    if (
        not isinstance(value, str)
        or not value.startswith("sha256:")
        or len(value) != 71
        or any(char not in "0123456789abcdef" for char in value[7:])
    ):
        _receipt_invalid(location, "expected a SHA-256 fingerprint")


def _validate_hook_fingerprints(change: dict[str, Any], location: str) -> None:
    for field in (
        "nested_fingerprints",
        "command_fingerprints",
        "other_fingerprints",
        "nested_other_fingerprints",
        "metadata_fingerprints",
    ):
        for value in change.get(field, []):
            _validate_fingerprint(value, f"{location}.{field}")
    if change.get("group_fingerprint") is not None:
        _validate_fingerprint(change["group_fingerprint"], f"{location}.group_fingerprint")


def _validate_installs(installs: dict[str, Any], target: Path) -> None:
    from server.cli._install_common import INSTALL_CLIENTS

    for index, (key, entry) in enumerate(installs.items()):
        location = f"{target}: installs entry {index + 1}"
        if not isinstance(entry, dict):
            _receipt_invalid(location, "expected an installation object")
        for field in ("client", "server_name", "installed_at", "loom_version"):
            if not isinstance(entry.get(field), str) or not entry[field]:
                _receipt_invalid(f"{location}.{field}", "expected a nonempty string")
        if entry["client"] not in INSTALL_CLIENTS:
            _receipt_invalid(location, "unsupported client")
        if key != install_key(entry["client"], entry["server_name"]):
            _receipt_invalid(location, "installation key does not match client and server_name")
        if not isinstance(entry.get("changes"), list):
            _receipt_invalid(location, "changes must be a list")
        for number, change in enumerate(entry["changes"]):
            _validate_change(change, f"{location}.changes[{number}]")


def load_receipt(path: Path | None = None) -> dict[str, Any]:
    target = path or receipt_path()
    if not target.exists():
        return empty_receipt()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ReceiptError(f"could not read {target} ({e})") from e
    if not isinstance(data, dict) or data.get("version") != RECEIPT_VERSION:
        raise ReceiptError(f"{target} is not a version {RECEIPT_VERSION} install receipt")
    installs = data.get("installs")
    if not isinstance(installs, dict):
        raise ReceiptError(f"{target} has no installs object")
    _validate_installs(installs, target)
    return data


def save_receipt(receipt: dict[str, Any], path: Path | None = None) -> Path:
    target = path or receipt_path()
    return write_private(target, json.dumps(receipt, indent=2) + "\n", newline="")


def fingerprint(value: Any) -> str:
    canonical = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def fingerprint_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_utc() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _identity(change: dict[str, Any]) -> str:
    fields = (
        change.get("kind"),
        change.get("path"),
        change.get("key_path"),
        change.get("table"),
        change.get("event"),
        change.get("role"),
        change.get("key"),
        change.get("server_name"),
        change.get("cli"),
        change.get("version"),
    )
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _ordered(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for change in changes:
        unique[_identity(change)] = change
    return sorted(unique.values(), key=_identity)


def merge_changes(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged = {_identity(change): change for change in old}
    for change in new:
        identity = _identity(change)
        previous = merged.get(identity)
        if previous is None:
            merged[identity] = change
            continue
        combined = dict(change)
        if previous.get("file_created"):
            combined["file_created"] = True
        for flag in ("previous_present", "hooks_present", "event_present", "version_created"):
            if flag in previous:
                combined[flag] = previous[flag]
        directories = set(previous.get("created_dirs", [])) | set(change.get("created_dirs", []))
        if directories:
            combined["created_dirs"] = sorted(directories)
        sections = list(previous.get("created_sections", []))
        for section in change.get("created_sections", []):
            if section not in sections:
                sections.append(section)
        if sections:
            combined["created_sections"] = sorted(sections)
        merged[identity] = combined
    return _ordered(list(merged.values()))


def forget_changes(receipt: dict[str, Any], identities: set[str]) -> bool:
    changed = False
    for entry in receipt["installs"].values():
        kept = [c for c in entry["changes"] if _identity(c) not in identities]
        changed = changed or kept != entry["changes"]
        entry["changes"] = kept
    return changed


def install_key(client: str, server_name: str) -> str:
    return client if server_name == "loom" else f"{client}/{server_name}"


def record_install(
    receipt: dict[str, Any],
    client: str,
    server_name: str,
    changes: list[dict[str, Any]],
    *,
    installed_at: str | None = None,
) -> bool:
    key = install_key(client, server_name)
    old = receipt["installs"].get(key)
    old_changes = old.get("changes", []) if isinstance(old, dict) else []
    merged = merge_changes(old_changes if isinstance(old_changes, list) else [], changes)
    unchanged = (
        isinstance(old, dict)
        and old.get("client") == client
        and old.get("server_name") == server_name
        and old.get("loom_version") == __version__
        and old_changes == merged
    )
    if unchanged:
        return False
    previous_time = old.get("installed_at") if isinstance(old, dict) else None
    receipt["installs"][key] = {
        "client": client,
        "server_name": server_name,
        "installed_at": previous_time or installed_at or now_utc(),
        "loom_version": __version__,
        "changes": merged,
    }
    return True


def install_entries(
    receipt: dict[str, Any], client: str | None = None, server_name: str | None = None
) -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    for key, entry in receipt.get("installs", {}).items():
        if not isinstance(entry, dict):
            continue
        if client is not None and entry.get("client") != client:
            continue
        if server_name is not None and entry.get("server_name") != server_name:
            continue
        entries.append((str(key), entry))
    return entries


def install_clients(receipt: dict[str, Any]) -> list[str]:
    return sorted(
        {
            str(entry.get("client"))
            for _, entry in install_entries(receipt)
            if isinstance(entry.get("client"), str)
        }
    )


_MISSING = object()


def _nested(data: Any, keys: list[str]) -> Any:
    value = data
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return _MISSING
        value = value[key]
    return value


def _parse_client_json(client: str, text: str | None) -> Any:
    if text is None:
        return None
    try:
        if client in ("zed", "opencode", "claude-code"):
            from server.cli.jsonc_edit import load_object

            return load_object(text)
        return json.loads(text)
    except Exception:  # noqa: BLE001 — an unreadable config is not a receipt failure
        return None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def hook_metadata(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        return {}
    return {
        key: value
        for key, value in entry.items()
        if key not in ("command", "bash", "powershell", "hooks")
    }


def _hook_fingerprints(client: str, entry: Any, entries: list[Any]) -> dict[str, Any]:
    from server.cli import install_hooks

    nested = entry.get("hooks", []) if client == "gemini" and isinstance(entry, dict) else []
    owned = [hook for hook in nested if install_hooks._ours(hook, install_hooks._OURS)]
    commands = owned if client == "gemini" else [entry]
    return {
        "nested_fingerprints": [fingerprint(hook) for hook in owned],
        "metadata_fingerprints": [
            fingerprint(hook_metadata(command)) for command in commands if hook_metadata(command)
        ],
        "command_fingerprints": [
            fingerprint(command[key])
            for command in commands
            if isinstance(command, dict)
            for key in ("command", "bash", "powershell")
            if key in command
        ],
        "group_fingerprint": (
            fingerprint({key: value for key, value in entry.items() if key != "hooks"})
            if client == "gemini" and isinstance(entry, dict)
            else None
        ),
        "other_fingerprints": [fingerprint(other) for other in entries if other is not entry],
        "nested_other_fingerprints": [fingerprint(hook) for hook in nested if hook not in owned],
    }


def _hook_owner_matches(
    hook: Any,
    original: list[Any],
    digest: str,
    owners: list[tuple[str, dict[str, Any]]],
) -> bool:
    for client, change in owners:
        if digest == change.get("fingerprint"):
            return True
        if client == "gemini" and isinstance(hook, dict):
            fingerprints = _hook_fingerprints("gemini", hook, original)
            if all(
                fingerprints.get(key) == change.get(key)
                for key in ("group_fingerprint", "nested_fingerprints")
            ):
                return True
    return False


def _copy_hook_fingerprints(source: dict[str, Any], target: dict[str, Any]) -> None:
    for field in (
        "nested_fingerprints",
        "command_fingerprints",
        "group_fingerprint",
        "other_fingerprints",
        "nested_other_fingerprints",
        "metadata_fingerprints",
    ):
        if field in source:
            target[field] = source[field]
        else:
            target.pop(field, None)


class ReceiptRecorder:
    """Snapshots the files an install touches, then records what changed in the receipt."""

    def __init__(self, path: Path | None = None, *, preview: InstallPreview | None = None) -> None:
        self.preview = preview
        self.path = (path or receipt_path()).expanduser().absolute()
        self.receipt = load_receipt(self.path)
        self._before: dict[Path, bytes | None] = {}
        self._mcp_paths: dict[str, Path] = {}
        self._modes: dict[Path, int | None] = {}
        self._written: dict[Path, bytes | None] = {}
        self._registrations: dict[Path, tuple[str, str]] = {}
        self._missing_dirs: set[Path] = set()
        self._resources: dict[Path, str] = {}
        self.conflicts: list[str] = []
        self._mutated: set[str] = set()
        self._prior_fingerprints: dict[str, str] = {}

    def _read_text(self, path: Path) -> str | None:
        if self.preview is not None:
            return self.preview.read(path)
        if path not in self._written:
            return self._before_text(path)
        raw = self._written[path]
        return raw.decode("utf-8") if raw is not None else None

    def _snapshot(self, path: Path) -> None:
        if path in self._before:
            return
        parent = path.parent
        while not parent.exists() and parent != parent.parent:
            self._missing_dirs.add(parent)
            parent = parent.parent
        try:
            self._before[path] = path.read_bytes()
            self._modes[path] = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            self._before[path] = None
            self._modes[path] = None

    def watch_writes(self) -> AbstractContextManager[None]:
        """Record every path this install actually writes or deletes."""
        return watch_writes(self._record_write, self._check_write)

    def _check_write(self, path: Path) -> None:
        if path.is_symlink():
            raise OSError(f"{path}: symlink was preserved")
        if path not in self._before:
            return
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        if current != self._written.get(path, self._before[path]):
            raise OSError(f"{path}: changed during install; left as it is")

    def _record_write(
        self, path: Path, data: bytes | None, registration: tuple[str, str] | None
    ) -> None:
        self._written[path] = data
        if registration is not None:
            self._registrations[path] = registration

    def _before_text(self, path: Path) -> str | None:
        self._snapshot(path)
        raw = self._before[path]
        if raw is None:
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def _file_created(self, path: Path) -> bool:
        self._snapshot(path)
        return self._before[path] is None and self._read_text(path) is not None

    def snapshot_paths(self, mcp_paths: dict[str, Path]) -> None:
        from server.cli._install_common import (
            claude_config_path,
            claude_settings_path,
            codex_config_path,
            loom_config_path,
        )
        from server.cli.install_hooks import hook_config
        from server.code.domain.clients import HOOK_INSTALL_CLIENTS

        self._mcp_paths = mcp_paths
        paths = {
            loom_config_path(),
            claude_config_path(),
            claude_settings_path(),
            codex_config_path(),
        }
        paths.update(mcp_paths.values())
        paths.update(hook_config(client) for client in HOOK_INSTALL_CLIENTS)
        self._resources.update(self._resource_paths())
        paths.update(self._resources)
        paths.update(
            Path(change["path"])
            for _, entry in install_entries(self.receipt)
            for change in entry["changes"]
            if change["kind"] in ("capture_wrapper", "bundle_file")
        )
        for path in paths:
            self._snapshot(path)

    def can_apply_codex(self, name: str) -> bool:
        """Check ownership when the preview cannot rewrite a valid Codex table."""
        from server.cli._install_common import codex_config_path
        from server.cli.install import _registration_servers

        path = codex_config_path()
        raw = self._before[path]
        try:
            servers = _registration_servers(
                "codex", path, raw.decode("utf-8") if raw is not None else None
            )
        except ValueError:
            return False
        if name not in servers:
            return True
        try:
            digest = fingerprint(servers[name])
        except (TypeError, ValueError):
            return False
        return any(
            change["kind"] == "cli_server"
            and change["path"] == str(path)
            and change["server_name"] == name
            and change["fingerprint"] == digest
            for _, entry in install_entries(self.receipt)
            for change in entry["changes"]
        )

    def _created_sections(self, before: Any, key_path: list[str]) -> list[list[str]]:
        if not isinstance(before, dict):
            return [key_path[:i] for i in range(1, len(key_path))]
        created: list[list[str]] = []
        for i in range(1, len(key_path)):
            prefix = key_path[:i]
            if _nested(before, prefix) is _MISSING:
                created.append(prefix)
        return created

    def _mcp_change(
        self, client: str, path: Path, name: str, *, file_created: bool
    ) -> dict[str, Any] | None:
        from server.identity.app.token_clients import config_path_keys

        after = _parse_client_json(client, self._read_text(path))
        key_path = [*config_path_keys(client), name]
        value = _nested(after, key_path)
        if value is _MISSING:
            return None
        before = _parse_client_json(client, self._before_text(path))
        return {
            "kind": "mcp_entry",
            "path": str(path),
            "key_path": key_path,
            "name": name,
            "fingerprint": fingerprint(value),
            "previous_present": _nested(before, key_path) is not _MISSING,
            "file_created": file_created,
            "created_sections": self._created_sections(before, key_path),
        }

    def _json_key_changes(
        self,
        path: Path,
        keys: list[tuple[list[str], str]],
        *,
        kind: str,
        file_created: bool,
    ) -> list[dict[str, Any]]:
        after = _parse_client_json("", self._read_text(path))
        if not isinstance(after, dict):
            return []
        before = _parse_client_json("", self._before_text(path))
        records: list[dict[str, Any]] = []
        for key_path, key in keys:
            value = _nested(after, key_path)
            if value is _MISSING:
                continue
            records.append(
                {
                    "kind": kind,
                    "path": str(path),
                    "key_path": key_path,
                    "key": key,
                    "fingerprint": fingerprint(value),
                    "previous_present": _nested(before, key_path) is not _MISSING,
                    "file_created": file_created,
                    "created_sections": self._created_sections(before, key_path),
                }
            )
        return records

    def _cli_changes(
        self,
        client: str,
        *,
        server_url: str,
        name: str,
        toolset: str,
        mcp_failed: set[str],
        force: bool,
    ) -> list[dict[str, Any]]:
        import shutil

        if client in mcp_failed:
            return []
        if client == "claude-code":
            from server.cli._install_common import claude_config_path
            from server.cli.doctor_client import claude_plugin_installed

            path = claude_config_path()
            binary = bool(shutil.which("claude"))
            mounted_by_plugin = (not force) and claude_plugin_installed(Path.home(), env=os.environ)
            installed = binary and not mounted_by_plugin
            doc = _parse_client_json(client, self._read_text(path))
            before_doc = _parse_client_json(client, self._before_text(path))
            key_path = ["mcpServers", name]
            value = _nested(doc, key_path)
            record: dict[str, Any] = {
                "kind": "cli_server",
                "cli": "claude",
                "path": str(path),
                "server_name": name,
                "scope": "user",
                "installed": installed,
                "fingerprint": fingerprint(value) if value is not _MISSING else None,
                "previous_present": _nested(before_doc, key_path) is not _MISSING,
                "file_created": self._file_created(path),
                "created_sections": self._created_sections(before_doc, key_path),
            }
            record["installed"] = installed and value is not _MISSING
            if not installed or value is _MISSING:
                return []
            return [record]
        if client == "codex":
            from server.cli._install_common import codex_config_path

            path = codex_config_path()
            installed = bool(shutil.which("codex"))
            record = {
                "kind": "cli_server",
                "cli": "codex",
                "path": str(path),
                "server_name": name,
                "scope": "user",
                "installed": installed,
                "fingerprint": None,
                "previous_present": False,
                "file_created": self._file_created(path),
            }
            try:
                import tomllib

                after_text = self._read_text(path)
                before_text = self._before_text(path)
                after = tomllib.loads(after_text) if after_text else {}
                before = tomllib.loads(before_text) if before_text else {}
            except (OSError, ValueError):
                return []
            server = _nested(after, ["mcp_servers", name])
            if server is not _MISSING:
                record["fingerprint"] = fingerprint(server)
            record["previous_present"] = _nested(before, ["mcp_servers", name]) is not _MISSING
            before_tools = _nested(before, ["mcp_servers", name, "tools"])
            after_tools = _nested(after, ["mcp_servers", name, "tools"])
            record["installed"] = installed and server is not _MISSING
            records = [record] if record["installed"] else []
            if isinstance(after_tools, dict):
                from server.code.domain.units import LARGE_REPLY_TOOLS

                for tool in LARGE_REPLY_TOOLS:
                    if tool not in after_tools:
                        continue
                    previous = tool in before_tools if isinstance(before_tools, dict) else False
                    before_value = (
                        before_tools.get(tool) if isinstance(before_tools, dict) else _MISSING
                    )
                    if previous and before_value == after_tools[tool]:
                        continue
                    records.append(
                        {
                            "kind": "toml_table",
                            "path": str(path),
                            "table": f"mcp_servers.{name}.tools.{tool}",
                            "table_parts": ["mcp_servers", name, "tools", tool],
                            "fingerprint": fingerprint(after_tools[tool]),
                            "previous_present": bool(previous),
                            "file_created": self._file_created(path),
                        }
                    )
            return records
        return []

    def _hook_changes(self, client: str, *, hook_failed: set[str]) -> list[dict[str, Any]]:
        from server.cli import install_hooks

        if client in hook_failed:
            return []
        path = install_hooks.hook_config(client)
        after = self._read_text(path)
        if after is None:
            return []
        file_created = self._file_created(path)
        records: list[dict[str, Any]] = []
        if client == "opencode":
            if install_hooks._OURS.search(after):
                records.append(
                    {
                        "kind": "plugin_file",
                        "path": str(path),
                        "fingerprint": fingerprint_text(after),
                        "file_created": file_created,
                    }
                )
                for version in sorted(set(install_hooks._OURS.findall(after))):
                    records.append(
                        {
                            "kind": "bundle",
                            "path": str(install_hooks.bundles_dir() / version),
                            "version": version,
                            "file_created": False,
                        }
                    )
            return records
        try:
            doc = json.loads(after)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            hooks = doc.get("hooks")
            if isinstance(hooks, dict):
                for event, entries in hooks.items():
                    if not isinstance(entries, list):
                        continue
                    for entry in entries:
                        rendered = json.dumps(entry)
                        if not (
                            install_hooks._OURS.search(rendered)
                            or install_hooks._CAPTURE.search(rendered)
                        ):
                            continue
                        role = "capture" if install_hooks._CAPTURE.search(rendered) else "code"
                        records.append(
                            {
                                "kind": "hook_entry",
                                "path": str(path),
                                "event": event,
                                "role": role,
                                "hooks_present": isinstance(
                                    _nested(
                                        _parse_client_json("", self._before_text(path)), ["hooks"]
                                    ),
                                    dict,
                                ),
                                "event_present": isinstance(
                                    _nested(
                                        _parse_client_json("", self._before_text(path)),
                                        ["hooks", event],
                                    ),
                                    list,
                                ),
                                "fingerprint": fingerprint(entry),
                                **_hook_fingerprints(client, entry, entries),
                                "version_created": (
                                    _nested(
                                        _parse_client_json("", self._before_text(path)), ["version"]
                                    )
                                    is _MISSING
                                    and doc.get("version") == 1
                                ),
                                "file_created": file_created,
                            }
                        )
                for version in sorted(set(install_hooks._OURS.findall(after))):
                    if install_hooks._CAPTURE.search(after):
                        wrapper = install_hooks.bundles_dir() / version / install_hooks._WRAPPER
                        if self._read_text(wrapper) is not None:
                            records.append(
                                {
                                    "kind": "capture_wrapper",
                                    "path": str(wrapper),
                                    "fingerprint": fingerprint_text(self._read_text(wrapper) or ""),
                                    "file_created": False,
                                }
                            )
                    records.append(
                        {
                            "kind": "bundle",
                            "path": str(install_hooks.bundles_dir() / version),
                            "version": version,
                            "file_created": False,
                        }
                    )
        return records

    def _shared_config_changes(
        self, client: str, *, record_sessions: bool | None
    ) -> list[dict[str, Any]]:
        from server.cli._install_common import loom_config_path

        path = loom_config_path()
        after = _parse_client_json("", self._read_text(path))
        before = _parse_client_json("", self._before_text(path))
        if not isinstance(after, dict):
            return []
        file_created = self._file_created(path)
        keys: list[tuple[list[str], str]] = []
        for key in ("url", "token", "shunt_max_lines", "shunt_read_cap"):
            if key in after:
                keys.append(([key], key))
        if "record_sessions" in after:
            previous = _nested(before, ["record_sessions"])
            changed = previous is _MISSING or previous != after["record_sessions"]
            if record_sessions is not None or changed:
                keys.append((["record_sessions"], "record_sessions"))
        return self._json_key_changes(path, keys, kind="config_key", file_created=file_created)

    def _inherit_ownership(self, change: dict[str, Any], identity: str) -> dict[str, Any] | None:
        existing = [
            old for _, entry in install_entries(self.receipt) for old in entry.get("changes", [])
        ]
        for old in existing:
            if old.get("path") == change["path"]:
                if old.get("file_created"):
                    change["file_created"] = True
                if old.get("created_dirs"):
                    change["created_dirs"] = sorted(
                        set(change.get("created_dirs", [])) | set(old["created_dirs"])
                    )
                if old.get("created_sections") and change.get("key_path"):
                    key_path = change["key_path"]
                    sections = change.setdefault("created_sections", [])
                    for section in old["created_sections"]:
                        if section == key_path[: len(section)] and section not in sections:
                            sections.append(section)
        previous = next((old for old in existing if _identity(old) == identity), None)
        if previous is not None:
            for flag in ("previous_present", "hooks_present", "event_present", "version_created"):
                if flag in previous:
                    change[flag] = previous[flag]
        return previous

    def _managed_file(
        self,
        change: dict[str, Any],
        previous: dict[str, Any] | None,
        before: str | None,
        identity: str,
    ) -> bool:
        if previous is None:
            change["file_created"] = before is None
            change["previous_present"] = before is not None
        mutated = before is None or fingerprint_text(before) != change["fingerprint"]
        if mutated:
            if (
                previous is not None
                and before is not None
                and fingerprint_text(before) != previous["fingerprint"]
            ):
                self.conflicts.append(f"{change['path']}: managed file changed since install")
                return False
            if (
                previous is None
                and before is not None
                and change["kind"]
                in (
                    "plugin_file",
                    "capture_wrapper",
                )
            ):
                self.conflicts.append(
                    f"{change['path']}: conflicting unowned "
                    f"{'plugin file' if change['kind'] == 'plugin_file' else 'capture wrapper'}; "
                    "preserve it before installing"
                )
            self._mutated.add(identity)
        if previous is not None and not mutated:
            change["fingerprint"] = previous["fingerprint"]
        return previous is not None or mutated

    def check_hook_drift(self) -> None:
        from collections import Counter

        from server.cli import install_hooks

        owners: dict[tuple[Path, str, str], list[tuple[str, dict[str, Any]]]] = {}
        paths: set[Path] = set()
        for _, entry in install_entries(self.receipt):
            client = str(entry.get("client", ""))
            for change in entry.get("changes", []):
                if change.get("kind") != "hook_entry":
                    continue
                path = Path(str(change.get("path", "")))
                event = str(change.get("event", ""))
                role = str(change.get("role", "code"))
                owners.setdefault((path, event, role), []).append((client, change))
                paths.add(path)
        for path in sorted(paths):
            before = self._before_text(path)
            after = self._read_text(path)
            if before == after:
                continue
            hooks_before = _nested(_parse_client_json("", before), ["hooks"])
            if not isinstance(hooks_before, dict):
                continue
            hooks_after = _nested(_parse_client_json("", after), ["hooks"])
            for event, original in hooks_before.items():
                if not isinstance(original, list):
                    continue
                updated = hooks_after.get(event) if isinstance(hooks_after, dict) else None
                kept = (
                    Counter(map(fingerprint, updated)) if isinstance(updated, list) else Counter()
                )
                used: set[str] = set()
                for hook in original:
                    digest = fingerprint(hook)
                    role = (
                        "capture" if install_hooks._ours(hook, install_hooks._CAPTURE) else "code"
                    )
                    candidates = owners.get((path, event, role), [])
                    if kept[digest]:
                        kept[digest] -= 1
                        if candidates and _hook_owner_matches(hook, original, digest, candidates):
                            used.add(role)
                        continue
                    if not candidates or role in used:
                        conflict = f"{path}: unowned hooks in {event} would be removed"
                        if conflict not in self.conflicts:
                            self.conflicts.append(conflict)
                        continue
                    if not _hook_owner_matches(hook, original, digest, candidates):
                        self.conflicts.append(f"{path}: hook entry changed since install")
                        continue
                    used.add(role)

    def _managed(
        self, change: dict[str, Any], *, client: str, replace_claude_env: bool = False
    ) -> bool:
        identity = _identity(change)
        previous = self._inherit_ownership(change, identity)
        path = Path(change["path"])
        kind = change["kind"]
        before = self._before_text(path)
        if kind == "bundle":
            return False
        if kind in ("plugin_file", "capture_wrapper", "bundle_file"):
            return self._managed_file(change, previous, before, identity)
        if kind == "hook_entry":
            doc = _parse_client_json("", before)
            entries = _nested(doc, ["hooks", change["event"]])
            if isinstance(entries, list):
                if any(fingerprint(entry) == change["fingerprint"] for entry in entries):
                    if previous is not None:
                        change["fingerprint"] = previous["fingerprint"]
                        _copy_hook_fingerprints(previous, change)
                    return previous is not None
                from server.cli import install_hooks

                pattern = (
                    install_hooks._CAPTURE if change["role"] == "capture" else install_hooks._OURS
                )
                if previous is None:
                    change["previous_present"] = any(
                        install_hooks._ours(entry, pattern) for entry in entries
                    )
            self._mutated.add(identity)
            return True
        if kind in ("cli_server", "toml_table") and (
            kind == "toml_table" or change.get("cli") == "codex"
        ):
            import tomllib

            doc = tomllib.loads(before) if before else {}
            keys = (
                (change.get("table_parts") or change["table"].split("."))
                if kind == "toml_table"
                else ["mcp_servers", change["server_name"]]
            )
        else:
            doc = _parse_client_json(client if kind in ("mcp_entry", "cli_server") else "", before)
            keys = change.get("key_path") or ["mcpServers", change["server_name"]]
        value = _nested(doc, keys)
        mutated = value is _MISSING or fingerprint(value) != change["fingerprint"]
        if mutated:
            self._mutated.add(identity)
        if previous is not None:
            owned_fingerprint = self._prior_fingerprints.get(identity, previous.get("fingerprint"))
            if (
                (mutated or kind == "cli_server")
                and value is not _MISSING
                and owned_fingerprint is not None
                and fingerprint(value) != owned_fingerprint
                and kind in ("mcp_entry", "cli_server", "toml_table", "env_key", "config_key")
            ):
                self.conflicts.append(
                    f"{path}: conflicting entry changed since install; "
                    "preserve it or remove it before installing"
                )
                return False
            if not mutated:
                change["fingerprint"] = previous["fingerprint"]
            return True
        if (
            (mutated or kind == "cli_server")
            and value is not _MISSING
            and kind in ("mcp_entry", "cli_server", "env_key", "config_key")
        ):
            replaceable = False
            if (
                replace_claude_env
                and kind == "env_key"
                and change.get("key") in ("LOOM_BASE_URL", "LOOM_API_KEY")
            ):
                from server.cli._install_common import claude_settings_path

                replaceable = path == claude_settings_path()
            if not replaceable and (
                kind not in ("env_key", "config_key")
                or change.get("key") in ("url", "token", "LOOM_BASE_URL", "LOOM_API_KEY")
            ):
                self.conflicts.append(
                    f"{path}: conflicting unowned entry; preserve it or move it before installing"
                )
        return mutated

    def _refresh_fingerprints(self, client: str, name: str, changes: list[dict[str, Any]]) -> bool:
        changed = False
        # Only changed snapshots can supply a new drift fingerprint.
        for change in changes:
            if _identity(change) not in self._mutated:
                own = self.receipt["installs"].get(install_key(client, name), {})
                prior = next(
                    (old for old in own.get("changes", []) if _identity(old) == _identity(change)),
                    None,
                )
                if prior is not None:
                    change["fingerprint"] = prior["fingerprint"]
                continue
            for _, entry in install_entries(self.receipt):
                for old in entry.get("changes", []):
                    if _identity(old) == _identity(change):
                        if old.get("fingerprint") != change.get("fingerprint"):
                            old["fingerprint"] = change.get("fingerprint")
                            _copy_hook_fingerprints(change, old)
                            changed = True
        return changed

    def _record_created_dirs(self, changes: list[dict[str, Any]]) -> None:
        for change in changes:
            path = Path(change["path"])
            created_dirs = [
                str(directory)
                for directory in self._missing_dirs
                if directory in path.parents and (directory.is_dir() or self.preview is not None)
            ]
            if created_dirs:
                change["created_dirs"] = sorted(created_dirs)

    def _resource_paths(self) -> dict[Path, str]:
        from server.cli import install_hooks

        try:
            root = install_hooks.bundles_dir() / install_hooks.bundle_version()
            paths = {
                root / source.relative_to(install_hooks.BUNDLE): "bundle_file"
                for source in install_hooks.BUNDLE.rglob("*")
                if source.is_file()
            }
            paths[root / install_hooks._WRAPPER] = "capture_wrapper"
            return paths
        except (install_hooks.HookInstallError, OSError):
            # Installation reports the bundle failure; existing ownership stays in the receipt.
            return {}

    def _resource_changes(self) -> list[dict[str, Any]]:
        """Use the pre-write inventory even if shipped metadata subsequently becomes unreadable."""
        changes = []
        for path, kind in self._resources.items():
            text = self._read_text(path)
            if text is not None:
                changes.append(
                    {
                        "kind": kind,
                        "path": str(path),
                        "fingerprint": fingerprint_text(text),
                        "file_created": self._file_created(path),
                    }
                )
        return changes

    def _removed_capture(self, clients: list[str]) -> set[str]:
        from server.cli import install_hooks
        from server.code.domain.clients import HOOK_INSTALL_CLIENTS

        removed = set()

        paths = {install_hooks.hook_config(c) for c in clients if c in HOOK_INSTALL_CLIENTS}
        for _, entry in install_entries(self.receipt):
            current = None
            for change in entry["changes"]:
                path = Path(change["path"])
                if path not in self._before or self._before[path] is None:
                    continue
                if change["kind"] == "capture_wrapper" and self._read_text(path) is None:
                    removed.add(_identity(change))
                elif (
                    change["kind"] == "hook_entry" and change["role"] == "capture" and path in paths
                ):
                    if current is None:
                        current = {
                            _identity(c)
                            for c in self._hook_changes(entry["client"], hook_failed=set())
                        }
                    if _identity(change) not in current and self._read_text(
                        path
                    ) != self._before_text(path):
                        removed.add(_identity(change))
        return removed

    def _removed_bundle_files(self) -> set[str]:
        if self.preview is None:
            deleted = {path for path, data in self._written.items() if data is None}
        else:
            deleted = {
                file.path
                for file in self.preview.files
                if file.before is not None and file.after is None
            }
        return {
            _identity(change)
            for _, entry in install_entries(self.receipt)
            for change in entry["changes"]
            if change["kind"] == "bundle_file" and Path(change["path"]) in deleted
        }

    def _removed_claude_token(self, path: Path) -> set[str]:
        keys = ["env", "LOOM_API_KEY"]
        before = _nested(_parse_client_json("", self._before_text(path)), keys)
        after = _parse_client_json("", self._read_text(path))
        if (
            before is _MISSING
            or not isinstance(after, dict)
            or _nested(after, keys) is not _MISSING
        ):
            return set()
        removed = set()
        held = fingerprint(before)
        for _, entry in install_entries(self.receipt, "claude-code"):
            for change in entry["changes"]:
                if change["kind"] != "env_key" or change["path"] != str(path):
                    continue
                if change["key_path"] != keys:
                    continue
                if change["fingerprint"] != held:
                    self.conflicts.append(f"{path}: LOOM_API_KEY changed since install")
                    return set()
                removed.add(_identity(change))
        return removed

    def rollback(self) -> None:
        from server.cli.install import _undo_cli_registration
        from server.cli.jsonc_edit import JsoncEditError

        written: list[Path] = []
        for path, final in self._written.items():
            if path not in self._before or path.is_symlink():
                # A path the snapshot did not cover cannot be restored safely.
                continue
            before = self._before[path]
            mode = self._modes.get(path)
            try:
                current = path.read_bytes() if path.exists() else None
            except OSError:
                continue
            if current != final:
                continue  # something changed after the installer wrote it
            if path in self._registrations:
                cli, name = self._registrations[path]
                try:
                    _undo_cli_registration(cli, path, name, before, final)
                except (OSError, ValueError, JsoncEditError):
                    continue
            elif before is None:
                path.unlink(missing_ok=True)
            elif current != before:
                write_private(path, before.decode("utf-8"), newline="")
            if mode is not None:
                try:
                    os.chmod(path, mode)
                except OSError:
                    pass
            written.append(path)
        for directory in sorted(self._missing_dirs, key=lambda p: len(p.parts), reverse=True):
            if not any(directory in path.parents for path in written):
                continue
            try:
                directory.rmdir()
            except OSError:
                pass

    def collect(
        self,
        clients: list[str],
        *,
        server_url: str,
        name: str,
        toolset: str,
        mcp_failed: set[str],
        hook_failed: set[str],
        record_sessions: bool | None = None,
        force: bool = False,
        replace_claude_env: bool = False,
    ) -> None:
        from server.cli._install_common import claude_settings_path
        from server.code.domain.clients import HOOK_INSTALL_CLIENTS

        self._prior_fingerprints = {}
        for _, entry in install_entries(self.receipt):
            for old in entry.get("changes", []):
                if isinstance(old, dict) and old.get("fingerprint"):
                    self._prior_fingerprints.setdefault(_identity(old), old["fingerprint"])
        removed = self._removed_capture(clients) | self._removed_bundle_files()
        if replace_claude_env and "claude-code" in clients:
            removed |= self._removed_claude_token(claude_settings_path())
        changed = forget_changes(self.receipt, removed)
        config_changes = self._shared_config_changes("", record_sessions=record_sessions)
        for client in clients:
            changes: list[dict[str, Any]] = []
            if client == "claude-code":
                changes.extend(
                    self._cli_changes(
                        client,
                        server_url=server_url,
                        name=name,
                        toolset=toolset,
                        mcp_failed=mcp_failed,
                        force=force,
                    )
                )
                settings = claude_settings_path()
                after = _parse_client_json("", self._read_text(settings))
                keys = [
                    (["env", "LOOM_BASE_URL"], "LOOM_BASE_URL"),
                    (["env", "LOOM_API_KEY"], "LOOM_API_KEY"),
                ]
                if record_sessions is not None or isinstance(
                    _nested(after, ["env", "LOOM_RECORD_SESSIONS"]), str
                ):
                    keys.append((["env", "LOOM_RECORD_SESSIONS"], "LOOM_RECORD_SESSIONS"))
                changes.extend(
                    self._json_key_changes(
                        settings,
                        keys,
                        kind="env_key",
                        file_created=self._file_created(settings),
                    )
                )
            elif client == "codex":
                changes.extend(
                    self._cli_changes(
                        client,
                        server_url=server_url,
                        name=name,
                        toolset=toolset,
                        mcp_failed=mcp_failed,
                        force=force,
                    )
                )
            else:
                path = self._mcp_paths[client]
                if client not in mcp_failed:
                    change = self._mcp_change(
                        client, path, name, file_created=self._file_created(path)
                    )
                    if change is not None:
                        changes.append(change)
                if client in HOOK_INSTALL_CLIENTS:
                    changes.extend(self._hook_changes(client, hook_failed=hook_failed))
            changes.extend(dict(change) for change in config_changes)
            if client in HOOK_INSTALL_CLIENTS:
                changes.extend(self._resource_changes())
            changes = [
                change
                for change in changes
                if self._managed(
                    change,
                    client=client,
                    replace_claude_env=replace_claude_env and client == "claude-code",
                )
            ]
            self._record_created_dirs(changes)
            changed = self._refresh_fingerprints(client, name, changes) or changed
            if changes:
                changed = record_install(self.receipt, client, name, changes) or changed
        if changed:
            if self.preview is not None:
                self.preview.add(
                    self.path,
                    _read_text(self.path),
                    json.dumps(self.receipt, indent=2) + "\n",
                    "receipt",
                )
            else:
                save_receipt(self.receipt, self.path)
