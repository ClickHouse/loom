"""Receipt-driven `loom uninstall` and `loom install --remove`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from server.cli import install_hooks
from server.cli._install_common import INSTALL_CLIENTS, loom_config_path
from server.cli._paths import write_private
from server.cli.install_diff import InstallPreview
from server.cli.install_lock import InstallLockError, install_lock
from server.cli.install_receipt import (
    ReceiptError,
    _identity,
    fingerprint,
    fingerprint_text,
    forget_changes,
    hook_metadata,
    install_entries,
    load_receipt,
    merge_changes,
    receipt_path,
    save_receipt,
)
from server.cli.install_resources import RESOURCE_KINDS, ResourceError, consumer_texts, referenced
from server.cli.install_toml import remove_toml_table, restore_toml_comments, restore_toml_table
from server.cli.jsonc_edit import JsoncEditError, load_object, remove_nested_key, upsert_nested_key

_ORDER = {
    "cli_server": 0,
    "hook_entry": 1,
    "mcp_entry": 2,
    "env_key": 3,
    "toml_table": 4,
    "capture_wrapper": 5,
    "plugin_file": 6,
    "config_key": 7,
    "bundle": 8,
    "bundle_file": 9,
}
_MISSING = object()


class UninstallError(Exception):
    pass


_FileInput = tuple[bytes | None, int | None]
_RestoreEntry = Callable[[str | None], str]


def _require_direct_path(path: Path) -> None:
    if path.is_symlink():
        raise OSError("configuration path is a symbolic link")


def _read_input(path: Path) -> _FileInput:
    _require_direct_path(path)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as source:
            return source.read(), stat.S_IMODE(os.fstat(source.fileno()).st_mode)
    except FileNotFoundError:
        return None, None


class _RemovalJournal:
    """Restores the files an uninstall changed when the receipt cannot be saved."""

    def __init__(self) -> None:
        self._entries: list[tuple[Path, _FileInput, _FileInput, _RestoreEntry | None]] = []

    def record(
        self,
        path: Path,
        before: _FileInput,
        after: _FileInput,
        *,
        restore_entry: _RestoreEntry | None = None,
    ) -> None:
        self._entries.append((path, before, after, restore_entry))

    def rollback(self) -> None:
        restored: dict[Path, _FileInput] = {}
        for path, (before, mode), after, restore_entry in reversed(self._entries):
            try:
                current, current_mode = _read_input(path)
            except OSError:
                continue
            snapshot = (current, current_mode)
            if snapshot != after:
                if restore_entry is None or snapshot != restored.get(path):
                    continue
                # A later inverse edit can reformat this file while restoring its entry.
                try:
                    text = current.decode("utf-8") if current is not None else None
                    before = restore_entry(text).encode("utf-8")
                except (ValueError, JsoncEditError):
                    continue
                if current is not None:
                    mode = current_mode
            if before is None:
                path.unlink(missing_ok=True)
            else:
                if current != before:
                    write_private(path, before.decode("utf-8"), newline="")
                if mode is not None:
                    try:
                        os.chmod(path, mode)
                    except OSError:
                        pass
            restored[path] = (before, mode)


def _tilde(path: Path) -> str:
    return install_hooks.tilde(path)


def _nested(data: Any, key_path: Sequence[str]) -> Any:
    value = data
    for key in key_path:
        if not isinstance(value, dict) or key not in value:
            return _MISSING
        value = value[key]
    return value


def _config_fingerprint(value: Any) -> str | None:
    try:
        return fingerprint(value)
    except (TypeError, ValueError):
        # Valid TOML can contain dates or non-finite values a receipt cannot record.
        return None


def _without_codex_server(text: str, path: Path, key_path: Sequence[str]) -> str:
    updated = remove_toml_table(text, key_path, include_children=True)
    if _nested(tomllib.loads(updated), key_path) is not _MISSING:
        raise UninstallError(
            f"{_tilde(path)}: server '{key_path[-1]}' has no removable table header; left as it is"
        )
    return updated


def _restore_cli_entry(
    cli: str, text: str, key_path: Sequence[str], value: Any, fresh: str | None
) -> str:
    if cli == "claude":
        base = fresh if fresh and fresh.strip() else "{}"
        if _nested(load_object(base), key_path) is not _MISSING:
            raise ValueError("server already exists")
        restored, _ = upsert_nested_key(base, tuple(key_path[:-1]), key_path[-1], value)
    else:
        if _nested(tomllib.loads(fresh or ""), key_path) is not _MISSING:
            raise ValueError("server already exists")
        restored = restore_toml_table(text, fresh, key_path)
        tomllib.loads(restored)
    return restored


def _hook_matches(entry: Any, change: dict[str, Any], *, nested: bool = False) -> bool:
    expected = change.get("nested_fingerprints", []) if nested else [change["fingerprint"]]
    if fingerprint(entry) in expected:
        return True
    if not isinstance(entry, dict):
        return False
    pattern = install_hooks._CAPTURE if change.get("role") == "capture" else install_hooks._OURS
    commands = [entry[key] for key in ("command", "bash", "powershell") if key in entry]
    for command in commands:
        if fingerprint(command) in change.get("command_fingerprints", []):
            return True
        if isinstance(command, str) and pattern.search(command):
            if change.get("role") == "capture" or not install_hooks._CAPTURE.search(command):
                return True
    return nested and entry.get("name") == "loom-code-hook"


def _hook_candidates(
    entries: list[Any], change: dict[str, Any], *, nested: bool = False
) -> list[int]:
    known = change.get("nested_other_fingerprints" if nested else "other_fingerprints", [])
    return [
        index
        for index, entry in enumerate(entries)
        if _hook_matches(entry, change, nested=nested)
        or (
            fingerprint(entry) not in known
            and fingerprint(hook_metadata(entry)) in change.get("metadata_fingerprints", [])
        )
    ]


def _missing_nested_hook(entry: Any, change: dict[str, Any]) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("hooks"), list)
        and fingerprint(hook_metadata(entry)) == change.get("group_fingerprint")
        and not (
            Counter(map(fingerprint, entry["hooks"]))
            - Counter(change.get("nested_other_fingerprints", []))
        )
    )


@dataclass
class _Plan:
    client: str
    texts: dict[Path, str | None] = field(default_factory=dict)
    originals: dict[Path, str | None] = field(default_factory=dict)
    inputs: dict[Path, _FileInput] = field(default_factory=dict)
    created: set[Path] = field(default_factory=set)
    unlinks: set[Path] = field(default_factory=set)
    lines: list[str] = field(default_factory=list)
    line_key: set[str] = field(default_factory=set)
    drift: bool = False
    error: str = ""
    kept_servers: set[tuple[Path, str]] = field(default_factory=set)
    kept_hooks: bool = False


class _Run:
    def __init__(
        self,
        receipt: dict[str, Any],
        *,
        client: str,
        changes: list[dict[str, Any]],
        dry_run: bool,
        diff: bool,
        force: bool,
        preview: InstallPreview | None,
        journal: _RemovalJournal | None = None,
    ) -> None:
        self.receipt = receipt
        self.client = client
        self.changes = changes
        self.dry_run = dry_run
        self.diff = diff
        self.force = force
        self.preview = preview
        self.journal = journal
        self.plan = _Plan(client)
        self._config_cleanup_paths = {
            Path(str(change["path"]))
            for change in changes
            if isinstance(change, dict) and change.get("_config_cleanup")
        }
        self.verb = "would remove" if dry_run else "removed"
        self.message = ""
        self._consumers: list[str] | None = None
        self._pending: dict[Path, set[str]] = {}
        self.completed: set[str] = set()
        self._kept_change = False

    def warn(self, text: str) -> None:
        print(f"WARNING ({self.client}): {text}", file=sys.stderr)
        self.plan.drift = True
        self._kept_change = True

    def _line(self, key: str, line: str) -> None:
        if key not in self.plan.line_key:
            self.plan.line_key.add(key)
            self.plan.lines.append(line)

    def _preflight(self) -> None:
        paths: dict[Path, set[str]] = {}
        for change in self.changes:
            if change.get("kind") == "bundle":
                continue
            raw_path = str(change.get("path", ""))
            if not raw_path:
                continue
            path = Path(raw_path)
            paths.setdefault(path, set()).add(str(change.get("kind", "")))
        for path, kinds in paths.items():
            try:
                if self.preview is not None:
                    _require_direct_path(path)
                    raw = None
                    mode = None
                    text = self.preview.read(path)
                else:
                    raw, mode = _read_input(path)
                    text = raw.decode("utf-8") if raw is not None else None
            except (OSError, UnicodeDecodeError) as e:
                raise UninstallError(f"could not read {_tilde(path)} ({e})") from e
            self.plan.texts[path] = text
            self.plan.originals[path] = text
            self.plan.inputs[path] = (raw, mode)
            if text is None:
                continue
            try:
                if "toml_table" in kinds or "cli_server" in kinds and self._is_codex_cli(path):
                    if text.strip():
                        tomllib.loads(text)
                elif kinds & {"mcp_entry", "config_key", "env_key"} or "cli_server" in kinds:
                    load_object(text)
                elif "hook_entry" in kinds:
                    if text.strip():
                        doc = json.loads(text)
                        if not isinstance(doc, dict):
                            raise ValueError("top level is not an object")
            except (ValueError, JsoncEditError, json.JSONDecodeError) as e:
                raise UninstallError(
                    f"could not read {_tilde(path)} ({e}); it was not changed"
                ) from e

    def _is_codex_cli(self, path: Path) -> bool:
        return any(
            change.get("cli") == "codex" and Path(change["path"]) == path for change in self.changes
        )

    def _drift(
        self, path: Path, label: str, value: Any, expected: Any, *, force: bool = False
    ) -> bool:
        if force or self.force:
            return False
        if expected is not None and _config_fingerprint(value) == expected:
            return False
        self.warn(
            f"{_tilde(path)}: {label} changed since install; left as it is (use --force to remove)"
        )
        return True

    def _remove_json(self, change: dict[str, Any], label: str, *, line: str) -> None:
        path = Path(str(change["path"]))
        text = self.plan.texts.get(path)
        if text is None:
            return
        key_path = list(change.get("key_path") or [])
        if not key_path:
            return
        try:
            doc = load_object(text)
            value = _nested(doc, key_path)
            if value is _MISSING:
                return
            if self._drift(
                path,
                label,
                value,
                change.get("fingerprint"),
                force=bool(change.get("_synthetic")),
            ):
                return
            prune = {tuple(p) for p in change.get("created_sections", [])}
            updated, _ = remove_nested_key(
                text, tuple(key_path[:-1]), key_path[-1], prune_sections=prune or set()
            )
        except (JsoncEditError, KeyError, TypeError, ValueError) as e:
            raise UninstallError(f"{_tilde(path)} could not be read ({e})") from e
        if updated == text:
            return
        self.plan.texts[path] = updated
        if change.get("file_created"):
            self.plan.created.add(path)
        if not (change.get("_synthetic") or change.get("_config_cleanup")):
            self._line(line, line)

    def _remove_toml(self, change: dict[str, Any]) -> None:
        path = Path(str(change["path"]))
        text = self.plan.texts.get(path)
        if text is None or not text.strip():
            return
        table = str(change.get("table", ""))
        if not table:
            return
        parts = change.get("table_parts") or table.split(".")
        if (
            len(parts) >= 3
            and parts[0] == "mcp_servers"
            and (path, parts[1]) in self.plan.kept_servers
        ):
            self._kept_change = True
            return
        try:
            doc = tomllib.loads(text)
            value = _nested(doc, parts)
            if value is _MISSING:
                return
            if self._drift(path, table, value, change.get("fingerprint")):
                return
            updated = remove_toml_table(text, parts)
            if updated == text:
                raise UninstallError(
                    f"{_tilde(path)}: {table} has no removable table header; left as it is"
                )
        except (ValueError, TypeError) as e:
            raise UninstallError(f"{_tilde(path)} could not be read ({e})") from e
        if updated == text:
            return
        self.plan.texts[path] = updated
        if change.get("file_created"):
            self.plan.created.add(path)
        self._line(
            f"{path}:{table}",
            f"✓ {self.client}: {self.verb} output-limit table [{table}] from {_tilde(path)}",
        )

    def _cli_environment(self, cli: str, path: Path) -> dict[str, str]:
        env = dict(os.environ)
        if cli == "codex":
            env["CODEX_HOME"] = str(path.parent)
        elif path == Path.home() / ".claude.json":
            configured = env.get("CLAUDE_CONFIG_DIR")
            if configured and Path(configured).expanduser().resolve() == path.parent.resolve():
                env["CLAUDE_CONFIG_DIR"] = str(path.parent)
            else:
                env.pop("CLAUDE_CONFIG_DIR", None)
        else:
            env["CLAUDE_CONFIG_DIR"] = str(path.parent)
        return env

    def _remove_cli(self, change: dict[str, Any]) -> None:
        if not change.get("installed"):
            return
        cli = str(change.get("cli", ""))
        name = str(change.get("server_name", "loom"))
        path = Path(str(change.get("path", "")))
        text = self.plan.texts.get(path)
        if text is None or not text.strip():
            return
        if cli == "claude":
            try:
                doc = load_object(text)
            except JsoncEditError as e:
                raise UninstallError(f"{_tilde(path)} could not be read ({e})") from e
            key_path = ["mcpServers", name]
        else:
            try:
                doc = tomllib.loads(text)
            except ValueError as e:
                raise UninstallError(f"{_tilde(path)} could not be read ({e})") from e
            key_path = ["mcp_servers", name]
        value = _nested(doc, key_path)
        if value is _MISSING:
            return
        if self._drift(path, f"server '{name}'", value, change.get("fingerprint")):
            self.plan.kept_servers.add((path, name))
            return
        argv = [cli, "mcp", "remove", name]
        if cli == "claude":
            argv += ["-s", str(change.get("scope") or "user")]
        command = " ".join(argv)
        if self.dry_run:
            if self.diff and self.preview is not None:
                self.preview.note(f"{self.client}: would run: {command}")
            self._direct_cli(cli, path, name, change.get("created_sections", []))
            self._prune_created(path, change)
            self._line(
                f"cli:{path}:{name}",
                f"✓ {self.client}: {self.verb} CLI server '{name}' with `{command}`",
            )
            return
        if shutil.which(cli):
            if cli == "codex":
                # Check that the whole table can be recovered before calling the CLI.
                _without_codex_server(text, path, key_path)
            self._check_input(path)
            # The CLI may update unrelated settings while unregistering the server.
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                check=False,
                env=self._cli_environment(cli, path),
            )
            remaining = self._refresh_cli_config(cli, path, key_path, value, text)
            if remaining is _MISSING:
                self.completed.add(_identity(change))
                if cli == "codex":
                    self._complete_codex_tables(path, key_path)
            if proc.returncode:
                raise UninstallError(f"{cli} mcp remove exited {proc.returncode}")
        else:
            remaining = value
        if remaining is not _MISSING:
            self._direct_cli(cli, path, name, change.get("created_sections", []))
        self._prune_created(path, change)
        self._line(
            f"cli:{path}:{name}",
            f"✓ {self.client}: removed MCP entry '{name}' from {_tilde(path)}",
        )

    def _complete_codex_tables(self, path: Path, server: list[str]) -> None:
        for change in self.changes:
            if change["kind"] == "toml_table" and Path(change["path"]) == path:
                parts = change.get("table_parts") or change["table"].split(".")
                if parts[: len(server)] == server:
                    self.completed.add(_identity(change))

    def _refresh_cli_config(
        self, cli: str, path: Path, key_path: list[str], value: Any, text: str
    ) -> Any:
        try:
            raw, mode = _read_input(path)
            fresh = raw.decode("utf-8") if raw is not None else None
            current = (
                (load_object(fresh) if cli == "claude" else tomllib.loads(fresh))
                if fresh and fresh.strip()
                else {}
            )
        except (OSError, ValueError, JsoncEditError) as exc:
            raise UninstallError(
                f"{_tilde(path)}: unreadable after CLI removal; receipt was kept"
            ) from exc
        remaining = _nested(current, key_path)
        if remaining is not _MISSING and raw != self.plan.inputs[path][0]:
            before = _config_fingerprint(value)
            if before is None or _config_fingerprint(remaining) != before:
                raise UninstallError(
                    f"{_tilde(path)}: server changed during CLI removal; receipt was kept"
                )
        original = fresh
        if cli == "codex":
            fresh = restore_toml_comments(text, fresh, key_path)
        if remaining is _MISSING and self.journal is not None:
            restore_entry = partial(_restore_cli_entry, cli, text, key_path, value)
            try:
                restored = restore_entry(fresh)
            except (ValueError, JsoncEditError) as exc:
                raise UninstallError(
                    f"{_tilde(path)}: could not prepare CLI removal rollback; receipt was kept"
                ) from exc
            restore_mode = self.plan.inputs[path][1] if raw is None else mode
            self.journal.record(
                path,
                (restored.encode("utf-8"), restore_mode),
                (raw, mode),
                restore_entry=restore_entry,
            )
        self.plan.originals[path] = original
        self.plan.inputs[path] = (raw, mode)
        self.plan.texts[path] = fresh
        return remaining

    def _check_input(self, path: Path) -> None:
        if _read_input(path) != self.plan.inputs[path]:
            raise UninstallError(f"{_tilde(path)} changed during removal; left as it is")

    def _prune_created(self, path: Path, change: dict[str, Any]) -> None:
        if change.get("file_created"):
            self.plan.created.add(path)
        text = self.plan.texts.get(path)
        if text is None or not text.strip():
            if change.get("file_created"):
                self.plan.texts[path] = None
            return
        if not self._is_codex_cli(path):
            try:
                doc = load_object(text)
            except JsoncEditError:
                return
            for section in change.get("created_sections", []):
                key_path = list(section)
                if not key_path or _nested(doc, key_path) not in ({}, []):
                    continue
                updated, _ = remove_nested_key(
                    text, tuple(key_path[:-1]), key_path[-1], prune_sections={tuple(key_path)}
                )
                text = updated
                doc = load_object(text)
            self.plan.texts[path] = text

    def _direct_cli(
        self, cli: str, path: Path, name: str, created_sections: list[list[str]]
    ) -> None:
        text = self.plan.texts.get(path)
        if text is None:
            return
        if cli == "claude":
            try:
                updated, _ = remove_nested_key(
                    text,
                    ("mcpServers",),
                    name,
                    prune_sections={tuple(section) for section in created_sections},
                )
            except JsoncEditError as e:
                raise UninstallError(f"{_tilde(path)} could not be read ({e})") from e
            self.plan.texts[path] = updated
        else:
            self.plan.texts[path] = _without_codex_server(text, path, ("mcp_servers", name))

    def _keep_hook(self, path: Path, reason: str) -> None:
        self.plan.kept_hooks = True
        self.warn(f"{_tilde(path)}: {reason}; left as it is")

    def _select_hook(
        self, candidates: list[int], entries: list[Any], known: list[str], path: Path, label: str
    ) -> list[int]:
        if len(candidates) > 1:
            self._keep_hook(path, f"multiple {label} match the receipt")
            return []
        if not candidates and Counter(map(fingerprint, entries)) - Counter(known):
            self._keep_hook(path, f"{label} changed or ownership is unresolved")
        return candidates

    def _hook_indexes(self, entries: list[Any], change: dict[str, Any], path: Path) -> list[int]:
        candidates = _hook_candidates(entries, change)
        indexes = self._select_hook(
            candidates, entries, change.get("other_fingerprints", []), path, "hook entries"
        )
        if indexes and not _hook_matches(entries[indexes[0]], change):
            self._keep_hook(path, "hook command changed and ownership is unresolved")
            return []
        if indexes and not self.force and fingerprint(entries[indexes[0]]) != change["fingerprint"]:
            self._keep_hook(path, "hook entry changed since install (use --force to remove)")
            return []
        return indexes

    def _nested_command_indexes(self, entry: dict[str, Any], change: dict[str, Any]) -> list[int]:
        return _hook_candidates(entry["hooks"], change, nested=True)

    def _gemini_hook_groups(
        self, entries: list[Any], change: dict[str, Any], path: Path
    ) -> list[int]:
        candidates = [
            index
            for index, entry in enumerate(entries)
            if isinstance(entry, dict)
            and isinstance(entry.get("hooks"), list)
            and (
                self._nested_command_indexes(entry, change)
                or fingerprint(entry) not in change.get("other_fingerprints", [])
                and fingerprint(hook_metadata(entry)) == change.get("group_fingerprint")
                and not _missing_nested_hook(entry, change)
            )
        ]
        known = [*change.get("other_fingerprints", [])]
        known.extend(fingerprint(entry) for entry in entries if _missing_nested_hook(entry, change))
        return self._select_hook(candidates, entries, known, path, "hook groups")

    def _remove_nested_commands(
        self, entry: dict[str, Any], change: dict[str, Any], path: Path
    ) -> bool:
        commands = entry["hooks"]
        targets = self._select_hook(
            self._nested_command_indexes(entry, change),
            commands,
            change.get("nested_other_fingerprints", []),
            path,
            "hook commands",
        )
        if not targets:
            return False
        if not _hook_matches(commands[targets[0]], change, nested=True):
            self._keep_hook(path, "hook command changed and ownership is unresolved")
            return False
        metadata = {key: value for key, value in entry.items() if key != "hooks"}
        if not self.force and fingerprint(metadata) != change.get("group_fingerprint"):
            self._keep_hook(
                path, "hook group metadata changed since install (use --force to remove)"
            )
            return False
        index = targets[0]
        if not self.force and fingerprint(commands[index]) not in change.get(
            "nested_fingerprints", []
        ):
            self._keep_hook(path, "hook command changed since install (use --force to remove)")
            return False
        del commands[index]
        return True

    def _remove_hook_entries(self, entries: list[Any], change: dict[str, Any], path: Path) -> bool:
        if self.client != "gemini":
            indexes = self._hook_indexes(entries, change, path)
            for index in reversed(indexes):
                del entries[index]
            return bool(indexes)
        removed = False
        for index in reversed(self._gemini_hook_groups(entries, change, path)):
            entry = entries[index]
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                continue
            if self._remove_nested_commands(entry, change, path):
                removed = True
                if not entry["hooks"]:
                    del entries[index]
        return removed

    def _remove_hook(self, change: dict[str, Any]) -> bool:
        path = Path(str(change["path"]))
        text = self.plan.texts.get(path)
        if text is None or not text.strip():
            return False
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as e:
            raise UninstallError(f"{_tilde(path)} could not be read ({e})") from e
        if not isinstance(doc, dict):
            raise UninstallError(f"{_tilde(path)} top level is not an object")
        hooks = doc.get("hooks")
        if not isinstance(hooks, dict):
            if "hooks" in doc:
                self._keep_hook(path, "hooks section changed since install")
            return False
        event = str(change.get("event", ""))
        entries = hooks.get(event)
        if not isinstance(entries, list):
            if event in hooks:
                self._keep_hook(path, "hook event changed since install")
            return False
        if not self._remove_hook_entries(entries, change, path):
            return False
        if change.get("file_created"):
            self.plan.created.add(path)
        if entries:
            hooks[event] = entries
        else:
            if change.get("event_present"):
                hooks[event] = []
            else:
                del hooks[event]
        if not hooks and not change.get("hooks_present") and isinstance(doc, dict):
            doc.pop("hooks", None)
        if doc in ({}, {"version": 1}) and path not in self.plan.created:
            empty = (
                "{}"
                if self.client == "copilot" and self._owns_hook_version(path)
                else json.dumps(doc, indent=2) + "\n"
            )
            self.plan.texts[path] = empty
        else:
            self.plan.texts[path] = json.dumps(doc, indent=2) + "\n"
        line = f"✓ {self.client}: {self.verb} the code hook entries from {_tilde(path)}"
        self._line(str(path), line)
        return True

    def _resource_in_use(self, path: Path, kind: str) -> bool:
        if self.plan.error:
            self._kept_change = True
            return True
        try:
            if self._consumers is None:
                self._consumers = consumer_texts(
                    self.receipt, preview=self.preview, overrides=self.plan.texts
                )
        except ResourceError as exc:
            self.plan.error = str(exc)
            self.warn(f"{exc}; dependencies and receipt ownership were kept")
            return True
        if not referenced(path, kind, self._consumers):
            return False
        if not self.plan.kept_hooks:
            self.warn(
                f"{_tilde(path)} is still referenced; dependencies and receipt ownership were kept"
            )
        self.plan.kept_hooks = True
        self._kept_change = True
        return True

    def _remove_wrapper(self, change: dict[str, Any]) -> None:
        path = Path(str(change["path"]))
        text = self.plan.texts.get(path)
        if text is None:
            return
        if self.plan.kept_hooks:
            self._kept_change = True
            return
        if self._resource_in_use(path, "capture_wrapper"):
            return
        expected = change.get("fingerprint")
        if expected is not None and not self.force and fingerprint_text(text) != expected:
            self.warn(
                f"{_tilde(path)}: capture wrapper changed since install; left as it is "
                "(use --force to remove)"
            )
            return
        self.plan.texts[path] = None
        self.plan.unlinks.add(path)
        self._line(
            str(path),
            f"✓ {self.client}: {self.verb} the capture wrapper {_tilde(path)}",
        )

    def _remove_plugin(self, change: dict[str, Any]) -> None:
        path = Path(str(change["path"]))
        if change["kind"] == "bundle_file" and self._resource_in_use(path, "bundle_file"):
            return
        text = self.plan.texts.get(path)
        if text is None:
            return
        expected = change.get("fingerprint")
        if expected is not None and not self.force and fingerprint_text(text) != expected:
            self.warn(
                f"{_tilde(path)}: plugin file changed since install; left as it is "
                "(use --force to remove)"
            )
            return
        self.plan.texts[path] = None
        self.plan.unlinks.add(path)
        if change["kind"] != "bundle_file":
            self._line(
                str(path),
                f"✓ {self.client}: {self.verb} the code hook plugin {_tilde(path)}",
            )

    def _apply_change(self, change: dict[str, Any]) -> None:
        if change.get("previous_present") and not self.force:
            text = self.plan.texts.get(Path(change["path"]))
            if text is None:
                return
            kind = change["kind"]
            if kind in ("mcp_entry", "env_key", "config_key", "cli_server", "toml_table"):
                is_toml = kind == "toml_table" or change.get("cli") == "codex"
                doc = tomllib.loads(text) if is_toml else load_object(text)
                keys = (
                    change.get("key_path")
                    or change.get("table_parts")
                    or ["mcp_servers" if is_toml else "mcpServers", change["server_name"]]
                )
                if _nested(doc, keys) is _MISSING:
                    return
            if change["kind"] == "hook_entry":
                self.plan.kept_hooks = True
            if change["kind"] == "cli_server":
                self.plan.kept_servers.add((Path(change["path"]), change["server_name"]))
            self.warn(
                f"{_tilde(Path(change['path']))}: replaced a pre-existing value; "
                "its original value is not stored, so it was preserved (use --force to remove)"
            )
            return
        kind = str(change.get("kind", ""))
        if kind == "mcp_entry":
            path = Path(str(change["path"]))
            name = change.get("name", "loom")
            line = f"✓ {self.client}: {self.verb} MCP entry '{name}' from {_tilde(path)}"
            self._remove_json(change, f"entry '{name}'", line=line)
        elif kind == "config_key":
            path = Path(str(change["path"]))
            if self._resource_in_use(path, "config_key"):
                return
            key = change.get("key", "")
            line = f"✓ {self.client}: {self.verb} Loom key '{key}' from {_tilde(path)}"
            self._remove_json(change, f"key '{key}'", line=line)
        elif kind == "env_key":
            self._remove_env_key(change)
        elif kind == "toml_table":
            self._remove_toml(change)
        elif kind == "cli_server":
            self._remove_cli(change)
        elif kind == "hook_entry":
            self._remove_hook(change)
        elif kind == "capture_wrapper":
            self._remove_wrapper(change)
        elif kind in ("plugin_file", "bundle_file"):
            if kind == "bundle_file" and self.plan.drift:
                self._kept_change = True
                return
            self._remove_plugin(change)

    def _kept_claude_settings(self) -> set[Path]:
        kept: set[Path] = set()
        for _, entry in install_entries(self.receipt):
            changes = entry.get("changes", [])
            if not any(
                isinstance(item, dict)
                and item.get("kind") == "cli_server"
                and item.get("cli") == "claude"
                and (
                    Path(str(item.get("path", ""))),
                    str(item.get("server_name", "")),
                )
                in self.plan.kept_servers
                for item in changes
            ):
                continue
            for item in changes:
                if isinstance(item, dict) and item.get("kind") == "env_key":
                    kept.add(Path(str(item.get("path", ""))))
        return kept

    def _remove_env_key(self, change: dict[str, Any]) -> None:
        path = Path(change["path"])
        if self.client == "claude-code" and path in self._kept_claude_settings():
            self._kept_change = True
            return
        key = change["key"]
        line = f"✓ {self.client}: {self.verb} env key '{key}' from {_tilde(path)}"
        self._remove_json(change, f"env key '{key}'", line=line)

    def _owns_hook_version(self, path: Path) -> bool:
        return any(
            change.get("kind") == "hook_entry"
            and change.get("version_created")
            and Path(change["path"]) == path
            for change in self.changes
        )

    def _final_text(self, path: Path, original: str | None) -> str | None:
        if path in self.plan.unlinks:
            return None
        final = self.plan.texts.get(path)
        if final is None:
            return None
        try:
            stripped = final.strip()
            if path == loom_config_path() or path in self._config_cleanup_paths:
                if not stripped or not json.loads(final):
                    return None
            elif path in self.plan.created:
                if stripped in ("", "{}", "[]"):
                    return None
                if stripped.lstrip().startswith("{"):
                    doc = json.loads(final)
                    if doc == {} or doc == {"version": 1} and self._owns_hook_version(path):
                        return None
        except ValueError:
            pass
        return final

    def _changed(self) -> list[tuple[Path, str | None, str | None]]:
        changed: list[tuple[Path, str | None, str | None]] = []
        for path, original in self.plan.originals.items():
            final = self._final_text(path, original)
            if original != final:
                changed.append((path, original, final))
        return changed

    def _finish(self) -> None:
        changed = self._changed()
        changed_paths = {path for path, _, _ in changed}
        for path, identities in self._pending.items():
            if path not in changed_paths:
                self.completed.update(identities)
        if self.preview is not None:
            for path, original, final in changed:
                self.preview.add(path, original, final, self.client)
                self.completed.update(self._pending.get(path, set()))
            for line in self.plan.lines:
                self.preview.note(line)
                if not self.diff:
                    print(line)
            return
        if not self.dry_run:
            for path, _, final in changed:
                self._check_input(path)
                after = final.encode("utf-8") if final is not None else None
                after_mode = None
                if final is None:
                    path.unlink(missing_ok=True)
                else:
                    write_private(path, final, newline="")
                    after_mode = stat.S_IMODE(path.stat().st_mode) if os.name == "nt" else 0o600
                if self.journal is not None:
                    self.journal.record(
                        path,
                        self.plan.inputs[path],
                        (after, after_mode),
                    )
                self.completed.update(self._pending.get(path, set()))
        for line in self.plan.lines:
            print(line)

    def run(self) -> None:
        try:
            self._preflight()
            ordered = sorted(self.changes, key=lambda c: _ORDER.get(str(c.get("kind", "")), 50))
            for change in ordered:
                self._kept_change = False
                self._apply_change(change)
                if not self._kept_change and change["kind"] != "bundle":
                    path = Path(change["path"])
                    self._pending.setdefault(path, set()).add(_identity(change))
            self._finish()
        except (OSError, UninstallError) as e:
            self.message = str(e)
            raise
        finally:
            if self.client != "config":
                forget_changes(self.receipt, self.completed)


def _clean_config(
    receipt: dict[str, Any],
    *,
    dry_run: bool,
    diff: bool,
    force: bool,
    preview: InstallPreview | None,
    journal: _RemovalJournal | None = None,
) -> tuple[list[str], bool, str]:
    collected: list[dict[str, Any]] = []
    for _, entry in install_entries(receipt):
        for change in entry.get("changes", []):
            if isinstance(change, dict) and change.get("kind") == "config_key":
                collected.append({**change, "_config_cleanup": True})
    changes = merge_changes([], collected)
    run = _Run(
        receipt,
        client="config",
        changes=changes,
        dry_run=dry_run,
        diff=diff,
        force=force,
        preview=preview,
        journal=journal,
    )
    try:
        run.run()
    except (OSError, UninstallError) as e:
        return [], False, str(e)
    changed = run._changed()
    lines: list[str] = []
    verb = "would remove" if dry_run else "removed"
    for path, _, final in changed:
        if final is None:
            line = f"✓ config: {verb} {_tilde(path)}"
        else:
            line = f"✓ config: {verb} Loom keys from {_tilde(path)}"
        lines.append(line)
        if preview is not None:
            preview.note(line)
        elif not diff:
            print(line)
    return lines, run.plan.drift, ""


def _select_entries(
    receipt: dict[str, Any],
    clients: Sequence[str] | None,
    all_clients: bool,
    name: str | None,
) -> tuple[list[tuple[str, dict[str, Any]]], list[str], list[tuple[str, dict[str, Any]]]]:
    entries = install_entries(receipt)
    requested = list(clients or ())
    selected = []
    for key, entry in entries:
        if all_clients:
            match = name is None or entry.get("server_name") == name
        else:
            match = entry.get("client") in requested and (
                name is None or entry.get("server_name") == name
            )
        if match:
            selected.append((key, entry))
    return entries, requested, selected


def _remove_entry_phase(
    receipt: dict[str, Any],
    selected: list[tuple[str, dict[str, Any]]],
    *,
    dry_run: bool,
    diff: bool,
    force: bool,
    preview: InstallPreview | None,
    resources: bool,
    journal: _RemovalJournal | None = None,
) -> tuple[set[str], bool, bool]:
    complete: set[str] = set()
    drift = False
    failed = False
    selected_keys = {key for key, _ in selected}
    retained = {
        _identity(c)
        for key, owner in install_entries(receipt)
        if key not in selected_keys
        for c in owner.get("changes", [])
        if isinstance(c, dict)
    }
    for index, (key, entry) in enumerate(selected):
        later = {
            _identity(c)
            for _, owner in selected[index + 1 :]
            for c in owner.get("changes", [])
            if isinstance(c, dict)
        }
        client = str(entry.get("client", ""))
        changes = [
            c
            for c in entry.get("changes", [])
            if isinstance(c, dict)
            and c.get("kind") != "config_key"
            and (c.get("kind") in RESOURCE_KINDS) == resources
            and _identity(c) not in retained
            and _identity(c) not in later
        ]
        run = _Run(
            receipt=receipt,
            client=client,
            changes=changes,
            dry_run=dry_run,
            diff=diff,
            force=force,
            preview=preview,
            journal=journal,
        )
        try:
            run.run()
        except (OSError, UninstallError) as e:
            print(f"ERROR ({client}): {e}", file=sys.stderr)
            failed = True
            retained.update(_identity(c) for c in entry.get("changes", []))
            continue
        if run.plan.drift:
            retained.update(_identity(c) for c in entry.get("changes", []))
            drift = True
        else:
            complete.add(key)
        if not resources and not run.plan.lines and not run.plan.drift and not diff:
            print(f"{client}: nothing to remove")
    return complete, drift, failed


def _remove_entries(
    receipt: dict[str, Any],
    selected: list[tuple[str, dict[str, Any]]],
    *,
    dry_run: bool,
    diff: bool,
    force: bool,
    preview: InstallPreview | None,
    journal: _RemovalJournal | None = None,
) -> tuple[set[str], bool, bool]:
    complete, drift, failed = _remove_entry_phase(
        receipt,
        selected,
        dry_run=dry_run,
        diff=diff,
        force=force,
        preview=preview,
        resources=False,
        journal=journal,
    )
    ready = [(key, entry) for key, entry in selected if key in complete]
    complete, resource_drift, resource_failed = _remove_entry_phase(
        receipt,
        ready,
        dry_run=dry_run,
        diff=diff,
        force=force,
        preview=preview,
        resources=True,
        journal=journal,
    )
    return complete, drift or resource_drift, failed or resource_failed


def _report_missing(
    requested: list[str], receipt_clients: set[Any], selected_clients: set[Any]
) -> None:
    for client in requested:
        if client in receipt_clients:
            if client not in selected_clients:
                print(f"{client}: nothing to remove")
        else:
            print(f"{client}: nothing to remove")


def _pending_config_changes(
    receipt: dict[str, Any], preview: InstallPreview | None
) -> list[dict[str, Any]]:
    pending = []
    for _, entry in install_entries(receipt):
        for change in entry["changes"]:
            if change["kind"] != "config_key":
                continue
            path = Path(change["path"])
            try:
                text = (
                    preview.read(path) if preview is not None else path.read_text(encoding="utf-8")
                )
                if text is None or _nested(load_object(text), change["key_path"]) is _MISSING:
                    continue
            except FileNotFoundError:
                continue
            except (OSError, ValueError, JsoncEditError):
                pass  # Unreadable configuration still needs its ownership for a retry.
            pending.append(change)
    return merge_changes([], pending)


def _receipt_after_removal(
    receipt: dict[str, Any],
    complete: set[str],
    *,
    pending_config: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    installs = {key: entry for key, entry in receipt["installs"].items() if key not in complete}
    shared = [
        change
        for key, entry in install_entries(receipt)
        if key in complete
        for change in entry.get("changes", [])
        if change.get("kind") == "config_key"
    ]
    if pending_config is not None:
        shared = pending_config
        installs = {
            key: {**entry, "changes": [c for c in entry["changes"] if c["kind"] != "config_key"]}
            for key, entry in installs.items()
        }
        if not installs and shared:
            key, entry = next(
                (key, entry) for key, entry in install_entries(receipt) if key in complete
            )
            installs[key] = {**entry, "changes": []}
    if installs and shared:
        owner = next(iter(installs))
        installs[owner] = {
            **installs[owner],
            "changes": merge_changes(installs[owner]["changes"], shared),
        }
    return {**receipt, "installs": installs}


def _save_selected(
    receipt: dict[str, Any],
    complete: set[str],
    selected: list[tuple[str, dict[str, Any]]],
    *,
    dry_run: bool,
    pending_config: list[dict[str, Any]] | None = None,
) -> None:
    if dry_run or not selected:
        return
    receipt["installs"] = _receipt_after_removal(receipt, complete, pending_config=pending_config)[
        "installs"
    ]
    path = receipt_path()
    if not receipt.get("installs"):
        path.unlink(missing_ok=True)
    else:
        save_receipt(receipt, path)


def _print_preview(preview: InstallPreview) -> None:
    from server.cli.install import render_install_preview

    print(render_install_preview(preview), end="")


def uninstall(
    *,
    clients: Sequence[str] | None,
    all_clients: bool,
    name: str | None,
    dry_run: bool,
    diff: bool,
    force: bool,
    purge_config: bool,
) -> int:
    if not clients and not all_clients:
        print("ERROR: uninstall needs --client or --all", file=sys.stderr)
        return 2
    try:
        with install_lock(dry_run=dry_run or diff):
            return _uninstall_selected(
                clients=clients,
                all_clients=all_clients,
                name=name,
                dry_run=dry_run,
                diff=diff,
                force=force,
                purge_config=purge_config,
            )
    except InstallLockError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _uninstall_selected(
    *,
    clients: Sequence[str] | None,
    all_clients: bool,
    name: str | None,
    dry_run: bool,
    diff: bool,
    force: bool,
    purge_config: bool,
) -> int:
    if diff:
        dry_run = True
    try:
        receipt = load_receipt()
    except ReceiptError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    entries, requested, selected = _select_entries(receipt, clients, all_clients, name)
    directories = {
        Path(directory)
        for _, entry in selected
        for change in entry.get("changes", [])
        for directory in change.get("created_dirs", [])
    }
    selected_keys = {key for key, _ in selected}
    remaining = {
        key: entry for key, entry in receipt.get("installs", {}).items() if key not in selected_keys
    }
    preview = InstallPreview() if dry_run else None
    journal = _RemovalJournal() if preview is None else None
    complete, drift, failed = _remove_entries(
        receipt,
        selected,
        dry_run=dry_run,
        diff=diff,
        force=force,
        preview=preview,
        journal=journal,
    )
    last = bool(selected) and len(complete) == len(selected) and not remaining
    receipt_clients = {entry.get("client") for _, entry in entries}
    selected_clients = {entry.get("client") for _, entry in selected}
    _report_missing(requested, receipt_clients, selected_clients)
    pending_config = None
    if selected and (last or purge_config) and not drift and not failed:
        _, cfg_drift, cfg_message = _clean_config(
            receipt,
            dry_run=dry_run,
            diff=diff,
            force=force,
            preview=preview,
            journal=journal,
        )
        if cfg_message:
            print(f"ERROR (config): {cfg_message}", file=sys.stderr)
            failed = True
        drift = drift or cfg_drift
        pending_config = _pending_config_changes(receipt, preview)
    if preview is not None and selected:
        remaining_receipt = _receipt_after_removal(receipt, complete, pending_config=pending_config)
        target = receipt_path()
        preview.add(
            target,
            preview.read(target),
            json.dumps(remaining_receipt, indent=2) + "\n"
            if remaining_receipt["installs"]
            else None,
            "receipt",
        )
    save_failed = False
    try:
        _save_selected(receipt, complete, selected, dry_run=dry_run, pending_config=pending_config)
    except OSError as exc:
        print(f"ERROR: could not save install receipt ({exc})", file=sys.stderr)
        if journal is not None:
            journal.rollback()
        failed = True
        save_failed = True
    if not dry_run and not save_failed:
        for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
            try:
                directory.rmdir()
            except OSError:
                pass
    if diff and preview is not None:
        _print_preview(preview)
    return 1 if failed or drift else 0


def _remove_name(args: argparse.Namespace) -> str | None:
    value = getattr(args, "name", None)
    if not isinstance(value, str):
        return None
    return value


def _cmd_uninstall(args: argparse.Namespace) -> int:
    return uninstall(
        clients=getattr(args, "client", None),
        all_clients=bool(getattr(args, "all", False)),
        name=_remove_name(args),
        dry_run=bool(getattr(args, "dry_run", False)),
        diff=bool(getattr(args, "diff", False)),
        force=bool(getattr(args, "force", False)),
        purge_config=bool(getattr(args, "purge_config", False)),
    )


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "uninstall",
        help="Remove what `loom install` added for one or more clients from the install receipt: "
        "MCP entries, env keys, hooks, CLI-managed servers and config files; leaves "
        "~/.loom/token.",
    )
    p.add_argument(
        "--client",
        nargs="+",
        choices=list(INSTALL_CLIENTS),
        default=None,
        help="Client(s) to remove; omit with --all to remove every recorded client.",
    )
    p.add_argument("--all", action="store_true", help="Remove every client in the install receipt.")
    p.add_argument("--name", default=None, help="Only remove this server name (default: all).")
    p.add_argument("--dry-run", action="store_true", help="Print what would be removed.")
    p.add_argument(
        "--diff",
        action="store_true",
        help="Print redacted unified diffs of the changes without writing anything.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Remove entries the user changed since install (drift).",
    )
    p.add_argument(
        "--purge-config",
        action="store_true",
        help="Also remove Loom's keys from ~/.loom/config.json while other clients remain.",
    )
    p.set_defaults(func=_cmd_uninstall)
