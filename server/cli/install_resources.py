"""Receipt ownership and surviving consumers of shared install resources."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from server.cli.install_diff import InstallPreview
from server.cli.install_receipt import fingerprint_text, install_entries

RESOURCE_KINDS = frozenset({"capture_wrapper", "bundle_file"})


class ResourceError(Exception):
    """A consumer cannot safely be inspected."""


def resource_records(receipt: dict[str, Any]) -> dict[Path, list[dict[str, Any]]]:
    records: dict[Path, list[dict[str, Any]]] = {}
    for _, entry in install_entries(receipt):
        for change in entry["changes"]:
            if change["kind"] in RESOURCE_KINDS:
                records.setdefault(Path(change["path"]), []).append(change)
    return records


def owns_resource(path: Path, text: str, records: list[dict[str, Any]]) -> bool:
    return (
        bool(records)
        and not path.is_symlink()
        and all(
            not record.get("previous_present") and record["fingerprint"] == fingerprint_text(text)
            for record in records
        )
    )


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def consumer_texts(
    receipt: dict[str, Any],
    *,
    preview: InstallPreview | None = None,
    overrides: dict[Path, str | None] | None = None,
) -> list[str]:
    from server.cli.install_hooks import hook_config, tilde
    from server.code.domain.clients import HOOK_INSTALL_CLIENTS

    paths = {hook_config(client) for client in HOOK_INSTALL_CLIENTS}
    paths.update(
        Path(change["path"])
        for _, entry in install_entries(receipt)
        for change in entry["changes"]
        if change["kind"] in ("hook_entry", "plugin_file")
    )
    texts = []
    for path in sorted(paths):
        try:
            if overrides is not None and path in overrides:
                text = overrides[path]
            elif preview is not None:
                text = preview.read(path)
            else:
                text = path.read_bytes().decode("utf-8") if path.exists() else None
            if text:
                decoded = _strings(json.loads(text)) if path.suffix == ".json" else []
                texts.append(text + "\n" + "\n".join(decoded))
        except (OSError, ValueError) as exc:
            raise ResourceError(f"could not read {tilde(path)} ({exc})") from exc
    return texts


def referenced(path: Path, kind: str, texts: list[str]) -> bool:
    from server.cli.install_hooks import _OURS

    if kind == "config_key":
        return any(_OURS.search(text) or str(path) in text for text in texts)
    aliases: tuple[str, ...] = (
        str(path),
        path.as_uri(),
        str(path).replace(str(Path.home()), "~", 1),
    )
    if kind == "bundle_file":
        root = next((parent for parent in path.parents if parent.parent.name == "code-hook"), None)
        if root is not None:
            aliases = (*aliases, str(root), root.as_uri(), f"/code-hook/{root.name}/")
    return any(alias in text for text in texts for alias in aliases)


def remove_empty_directories(records: list[dict[str, Any]]) -> None:
    directories = {Path(d) for record in records for d in record.get("created_dirs", [])}
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass
