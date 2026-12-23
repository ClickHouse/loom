"""The scip-pyrightconfig.json that narrows a run_python_delta.sh delta to its window.

scip-python reads scip-pyrightconfig.json before pyrightconfig.json. For a delta with a base
the harness writes one: the checkout's pyrightconfig.json with `include` set to the window's
changed files, so scip-python indexes those and the files they import, directly or through
other files, and no other. Its first line marks it as the harness's. Each pass removes a
marked file before it indexes, since one a killed pass left behind would narrow the pass,
even a full one, to that window, and removes its own when it ends.

    pyright_window.py clear <checkout>
    pyright_window.py write <checkout> <changed.txt>

<changed.txt> is the window's NUL-separated list (lib.sh `window_files`). The window config
keeps the checkout's `exclude` as it is, so pyright applies it, or its defaults when it
names none, as in a whole-tree pass. With no `exclude`, pyright also leaves out each virtual
environment it walks into, but not an `include` file inside one, so the window leaves out
the changed files inside one. So a window leaves out what a whole-tree pass leaves out: a
changed file under `exclude` is indexed only when a window file imports it. One that only
unchanged files import keeps its old rows, and they read as current (no `scip_stale_files`),
until a window that changes both it and a file that imports it, or a first run, indexes it
again; deleting the entry's `scip_commit_py` row in loom.code_index_state starts a first
run. `write` writes nothing, and the pass indexes the whole tree, when the checkout has a
scip-pyrightconfig.json of its own, or a pyrightconfig.json that names an `include` or that
the harness cannot read as one plain JSON object of the checkout: a list of changed files
cannot stand in for what that config selects.
"""

from __future__ import annotations

import functools
import json
import os
import sys
from pathlib import Path

CONFIG = "scip-pyrightconfig.json"
# a comment line: pyright reads its config files as JSON with comments
MARK = "// written by run_python_delta.sh for one window and removed when the pass ends"
# more than any config holds
_READ_LIMIT = 1 << 20
USAGE = "usage: pyright_window.py clear <checkout> | write <checkout> <changed.txt>"
# what pyright looks for in a directory to take it for a virtual environment
VENV_MARKERS = (("bin", "activate"), ("Scripts", "activate"), ("pyvenv.cfg",))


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


def _names_exclude(config: dict[str, object]) -> bool:
    """The config names an `exclude` entry pyright reads: a relative path in a list."""
    exclude = config.get("exclude")
    return isinstance(exclude, list) and any(
        isinstance(entry, str) and not os.path.isabs(entry) for entry in exclude
    )


@functools.cache
def _is_venv(directory: Path) -> bool:
    return any(directory.joinpath(*marker).exists() for marker in VENV_MARKERS)


def _in_venv(checkout: Path, name: str) -> bool:
    """`name` lies in a virtual environment: a directory of the checkout, the checkout
    itself included, that pyright takes for one."""
    directory = checkout
    for part in ("", *Path(name).parent.parts):
        directory = directory / part
        if _is_venv(directory):
            return True
    return False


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
    # `exclude` stays as the checkout has it, so pyright reads it, or its defaults when there
    # is none, as it does for a whole-tree pass
    if not _names_exclude(config):
        # pyright then leaves out each virtual environment it walks into, but not an
        # `include` file inside one
        kept = [name for name in changed if not _in_venv(checkout, name)]
        if kept:
            changed = kept
        else:
            # an empty `include` would read as the whole tree: each file is named in both
            # lists, so pyright indexes none of them
            config["exclude"] = changed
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
