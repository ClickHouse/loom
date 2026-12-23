"""The scip-pyrightconfig.json that narrows a run_python_delta.sh delta to its window.

scip-python reads scip-pyrightconfig.json before pyrightconfig.json. For a delta with a
base the harness writes one: the checkout's pyrightconfig.json with `include` set to the
window's changed files, so scip-python indexes those and the files they import, directly
or through other files, and no other. Its first line marks it as the harness's. Each pass
removes a marked file before it indexes, since one a killed pass left behind would narrow
the pass, even a full one, to that window, and removes its own when it ends.

    pyright_window.py clear <checkout>
    pyright_window.py write <checkout> <changed.txt>

<changed.txt> is the window's NUL-separated list (lib.sh `window_files`). `write` writes
nothing, and the pass indexes the whole tree, when the checkout has a
scip-pyrightconfig.json of its own, when its pyrightconfig.json names its own `include`
or is not plain JSON, or when a changed file lies under an `exclude` entry: a list of
changed files cannot stand in for what that config selects. scip-python drops an
excluded file from `include`, while a whole-tree pass indexes it when a file it indexes
imports it.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import sys
from pathlib import Path

CONFIG = "scip-pyrightconfig.json"
# a comment line: pyright reads its config files as JSON with comments
MARK = "// written by run_python_delta.sh for one window and removed when the pass ends"
# more than any config holds
_READ_LIMIT = 1 << 20
# what pyright excludes when a config names no exclude
_DEFAULT_EXCLUDES = ["**/node_modules", "**/__pycache__", "**/.*"]
USAGE = "usage: pyright_window.py clear <checkout> | write <checkout> <changed.txt>"


def _read(path: Path, size: int) -> str | None:
    """Up to `size` characters of a regular file of the checkout; None for anything else.
    The repository names these files, and a link could lead to a device that never ends."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        with path.open(encoding="utf-8") as f:
            return f.read(size)
    except (OSError, ValueError):
        return None


def _exclude_pattern(entry: str) -> re.Pattern[str]:
    """pyright's pattern for an `exclude` entry, matched against "/" followed by a path
    of the checkout: the entry's path and everything below it, with `**` for any
    directories and `*` and `?` for characters of one name."""
    # pyright turns a backslash into a slash
    names = posixpath.normpath(entry.replace("\\", "/")).split("/")
    pattern = ""
    for name in names:
        if name in ("", "."):
            continue
        if name == "**":
            pattern += "(/[^/]+)*?"
        else:
            pattern += "/" + "".join(
                "[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in name
            )
    # case-blind, as pyright is on a case-insensitive file system: a match too many only
    # costs a whole-tree pass
    return re.compile(f"{pattern}($|/)", re.IGNORECASE)


def _excludes(config: dict[str, object]) -> list[re.Pattern[str]]:
    """The exclude entries scip-python applies: the config's relative paths, or pyright's
    defaults when it names none."""
    entries = config.get("exclude")
    own = [
        entry
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, str) and not posixpath.isabs(entry)
    ]
    return [_exclude_pattern(entry) for entry in own or _DEFAULT_EXCLUDES]


def clear(checkout: Path) -> None:
    """Remove the window config a pass wrote, never the checkout's own."""
    path = checkout / CONFIG
    text = _read(path, len(MARK) + 1)
    if text is not None and text.partition("\n")[0] == MARK:
        path.unlink()


def write(checkout: Path, changed: list[str]) -> str:
    """Write the window config over `changed`; the line the harness prints."""
    path = checkout / CONFIG
    if os.path.lexists(path):
        return f">> the checkout has its own {CONFIG}: indexing the whole tree"
    text = _read(checkout / "pyrightconfig.json", _READ_LIMIT + 1)
    if text is None or len(text) > _READ_LIMIT:
        return ">> pyrightconfig.json is a link, unreadable or too large: indexing the whole tree"
    try:
        config = json.loads(text)
    except ValueError:
        config = None
    if not isinstance(config, dict):
        return ">> pyrightconfig.json is not a plain JSON object: indexing the whole tree"
    if config.get("include"):
        return ">> pyrightconfig.json names an include: indexing the whole tree"
    excludes = _excludes(config)
    for name in changed:
        if any(exclude.match("/" + name) for exclude in excludes):
            return f">> {name} lies under an exclude entry: indexing the whole tree"
    config["include"] = changed
    # "x" fails on anything already at the name, a link to a file yet to exist included
    with path.open("x", encoding="utf-8") as f:
        f.write(f"{MARK}\n{json.dumps(config, indent=1)}\n")
    return f">> {CONFIG}: the window's {len(changed)} changed .py files"


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "clear":
        clear(Path(argv[1]))
    elif len(argv) == 3 and argv[0] == "write":
        names = Path(argv[2]).read_bytes().decode("utf-8").split("\0")
        print(write(Path(argv[1]), [name for name in names if name]))
    else:
        print(USAGE, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
