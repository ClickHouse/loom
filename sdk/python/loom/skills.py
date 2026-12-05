"""Read a skill folder from disk as the files `skill.check` takes.

    files = read_folder("skills/deploy-notes")
    report = await agent.call("skill.check", files=files)
    files.left_out        # what was not sent: ".git/", "__MACOSX/", ".DS_Store"

A skill folder holds a `SKILL.md` and text files beside it. `read_folder` sends
regular files only, each opened without following a link. A path with a segment that
starts with `.`, and a `__MACOSX` folder, is left out and listed. A link, a file that is
not a regular file, a path that resolves outside the folder and a file that is not
UTF-8 raise `FolderError`, which names the path: nothing is sent in its place.

The server holds the package rules (`skill.check` answers them); this module reads
files and parses none.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

__all__ = ["FolderError", "FolderFiles", "read_folder"]

# Folders an archive tool adds beside the files it packed.
_ARCHIVE_DIRS = frozenset({"__MACOSX"})


class FolderError(ValueError):
    """A skill folder that cannot be sent as it is; the message names the path."""


class FolderFiles(list[dict[str, str]]):
    """The folder's files as `{"path", "text"}`, sorted by the path's UTF-8 bytes, with
    `left_out`: the paths that were not read (a folder ends in `/`)."""

    left_out: list[str]

    def __init__(self) -> None:
        super().__init__()
        self.left_out = []


def _read(full: Path, rel: str, root: Path) -> str:
    if not full.resolve().is_relative_to(root):
        raise FolderError(f"{rel}: resolves outside the folder")
    # `O_NONBLOCK` and `O_NOFOLLOW` are Unix flags: where the platform has no
    # `O_NOFOLLOW`, the listing and the check above are what refuse a link. `O_BINARY` is
    # where an open is otherwise in text mode, which does not return the file's bytes.
    flags = os.O_RDONLY
    for name in ("O_NONBLOCK", "O_NOFOLLOW", "O_BINARY"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(full, flags)
    except OSError as e:
        raise FolderError(f"{rel}: cannot be opened without following a link") from e
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise FolderError(f"{rel}: not a regular file")
        raw = f.read()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise FolderError(f"{rel}: not UTF-8 text") from e


def _walk(directory: Path, prefix: str, root: Path, out: FolderFiles) -> None:
    with os.scandir(directory) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            rel = prefix + entry.name
            try:
                rel.encode("utf-8")
            except UnicodeEncodeError as e:
                raise FolderError(f"{rel!r}: the file name is not valid Unicode") from e
            is_dir = entry.is_dir(follow_symlinks=False)
            if entry.name.startswith(".") or (is_dir and entry.name in _ARCHIVE_DIRS):
                out.left_out.append(rel + "/" if is_dir else rel)
            elif entry.is_symlink():
                raise FolderError(f"{rel}: a link; a skill folder holds regular files only")
            elif is_dir:
                _walk(Path(entry.path), rel + "/", root, out)
            elif entry.is_file(follow_symlinks=False):
                out.append({"path": rel, "text": _read(Path(entry.path), rel, root)})
            else:
                raise FolderError(f"{rel}: not a regular file")


def read_folder(path: str | os.PathLike[str]) -> FolderFiles:
    """The files of the skill folder at `path`, ready for `skill.check`."""
    root = Path(path).resolve()
    if not root.is_dir():
        raise FolderError(f"{path}: not a folder")
    out = FolderFiles()
    _walk(root, "", root, out)
    out.sort(key=lambda f: f["path"].encode("utf-8"))
    out.left_out.sort()
    return out
