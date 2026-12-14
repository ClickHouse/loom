"""Facts of the git checkout a `loom docs` command runs in, read with `git` itself.

Each read answers None or '' where git is missing, slow, or the directory is not a
checkout: a command then acts as it would outside one."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Sequence

GIT_TIMEOUT_S = 1.0  # one read of local refs or config; a hung git never holds a command
COMMIT = re.compile(r"[0-9a-fA-F]{7,40}")  # a commit as a person or the server names it


def git(args: Sequence[str], cwd: str | None = None, timeout: float = GIT_TIMEOUT_S) -> str | None:
    """`git <args>`'s standard output without its line end; None when git is missing, does
    not finish within `timeout` seconds, exits non-zero or prints what does not decode (a
    path or remote URL that is not UTF-8)."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return None
    return done.stdout.rstrip("\n") if done.returncode == 0 else None


def toplevel(cwd: str | None = None) -> str | None:
    """The root of the checkout holding `cwd`; None outside one."""
    return git(["rev-parse", "--show-toplevel"], cwd) or None


def origin_repo(cwd: str | None = None) -> str:
    """The URL of the checkout's `origin` remote, which the server matches to a configured
    repository; '' outside a checkout or without that remote."""
    return git(["config", "--get", "remote.origin.url"], cwd) or ""


def trunk_ref(root: str | None = None) -> str:
    """The ref the checkout's trunk is read at: `origin/HEAD`'s target, else `origin/main`
    when that ref exists, else `main`."""
    head = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root)
    if head:
        return head
    if git(["rev-parse", "--verify", "--quiet", "refs/remotes/origin/main"], root) is not None:
        return "origin/main"
    return "main"


def commits_ahead(root: str | None, commit: str, ref: str) -> int | None:
    """How many commits `ref` holds that `commit` does not; None when either is unknown to
    the checkout, or `commit` (the server's) is not 7 to 40 hex characters, which git could
    read as an option."""
    if not COMMIT.fullmatch(commit):
        return None
    count = git(["rev-list", "--count", f"{commit}..{ref}"], root)
    return int(count) if count and count.isdigit() else None


def owner_name(url: str) -> str:
    """`owner/name`, lowercased, of a remote URL or a repository name; '' for one that names
    no owner and name."""
    parts = [p for p in re.split(r"[:/]", url.strip().rstrip("/").removesuffix(".git")) if p]
    return f"{parts[-2]}/{parts[-1]}".lower() if len(parts) >= 2 else ""


def file_in_checkout(target: str) -> tuple[str, str] | None:
    """(its path from the checkout root, the checkout's origin URL) when `target` is a file
    of the checkout holding the current directory and that checkout has an origin; None
    otherwise."""
    if not os.path.isfile(target) or (root := toplevel()) is None:
        return None
    path = os.path.relpath(os.path.realpath(target), os.path.realpath(root))
    origin = origin_repo(root)
    if path == os.pardir or path.startswith(os.pardir + os.sep) or not origin:
        return None
    return path.replace(os.sep, "/"), origin
