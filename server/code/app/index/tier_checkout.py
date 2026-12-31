"""A compiler tier's own checkout, moved to a commit with nothing an earlier build left:
a forced checkout and `git clean -ffdxq`, each a repository job. The tier cleans only
a tree it created or one at an exact path Loom derives for the entry, marked in the
checkout's git directory, which git clean never touches and a sandboxed job mounts
read-only. A tier only the tree calls for takes no tree at such a path that Loom left
no trace in (`unowned_sibling`, for every tier)."""

from __future__ import annotations

import asyncio
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from server.code.app.index import compiler_tier, tier_caches
from server.code.app.index.entry_paths import HOLDS_ENTRY_PATH, holds_entry_path, no_directory
from server.code.app.index.producer_inference import selected_by
from server.code.app.index.repo_registry import checkout_dir_for
from server.code.app.index.tier_health import ToolOutputError
from server.code.domain.index.repos import (
    checkout_for,
    default_checkout_dir,
    entry_checkout,
    sibling_checkout,
)
from server.settings import settings

if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig

CHECKOUT_MARKER = "loom-tier-checkout"  # in <checkout>/.git/

# git clean's line for a path it could not remove, relative to the checkout. The path
# never runs over the next "failed to remove ", so each search is linear in the text.
_FAILED_TO_REMOVE = re.compile(r"failed to remove ((?:(?!failed to remove ).)+?): ")


def checkout_tier(checkout: Path) -> str | None:
    """The tier `<checkout>/.git/loom-tier-checkout` names (its `tier=<name>` first line),
    read as a cache marker is read (tier_caches.read_marker); None for anything else, a
    `.git` that is not a real directory included."""
    git = checkout / ".git"
    try:
        if not stat.S_ISDIR(os.lstat(git).st_mode):
            return None
    except OSError:
        return None
    return tier_caches.read_marker(git / CHECKOUT_MARKER)


def fresh_checkout(checkout: Path) -> bool:
    """Whether `checkout` holds nothing of anyone's: missing, an empty directory, or a
    directory whose only entry is a `.git` directory with no `index` file (what
    _prepare_checkout's `git init` leaves when a worker dies before the marker: nothing
    is checked out). Reads only; links are not followed, and what cannot be read is not
    fresh."""
    git = checkout / ".git"
    try:
        mode = os.lstat(checkout).st_mode
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISDIR(mode):
        return False
    try:
        names = os.listdir(checkout)
        if names != [".git"]:
            return not names
        if not stat.S_ISDIR(os.lstat(git).st_mode):
            return False
    except OSError:
        return False
    try:
        os.lstat(git / "index")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def derived_checkout(cfg: RepoConfig, checkout: Path, tier: str) -> bool:
    """Whether `checkout` equals, compared resolved, one of the exact paths Loom derives
    for this entry's checkouts: code_scip_checkout_dir; <its directory>/checkout-<ns>
    (an operator entry's default, default_checkout_dir); the registry checkout of its
    org and namespace under code_repos_root (repo_registry.checkout_dir_for);
    sibling_checkout(<the entry's base checkout>, `tier`), the base being
    cfg.scip_checkout_dir or code_scip_checkout_dir. A directory that only sits beside
    them, the registry checkout of the same namespace in another org included, is not
    derived."""
    scalar = settings.code_scip_checkout_dir
    derived = (
        scalar,
        default_checkout_dir(scalar, cfg.namespace),
        checkout_dir_for(cfg.org, cfg.namespace),
        sibling_checkout(cfg.scip_checkout_dir or scalar, tier),
    )
    # realpath makes each absolute against the working directory, as checkout_for's
    # callers do, and folds a trailing slash, a `..` segment and a link
    return os.path.realpath(checkout) in {
        os.path.realpath(p) for p in derived if not no_directory(p)
    }


def _way_out(cfg: RepoConfig, tier: str) -> str:
    """What to do about a tree that keeps an inferred tier out of its directory."""
    if cfg.source == "registry":
        return "move it away"
    return (
        f"move it away, or list {tier} in the entry's scip_extra_producers to hand it over "
        "or in scip_excluded_producers to leave the tier out"
    )


def _fetched_by_loom(checkout: Path) -> bool:
    """Whether `compiler_tier.SCIP_HEAD_REF` is in the checkout's own `.git`: every worker's
    fetch leaves it there, those of builds that mark nothing included, and a clone of the
    tree does not copy it. A git that does not answer counts as no."""
    from server.code.app.index.gitrepo import auth_env

    ref = ("rev-parse", "--quiet", "--verify", compiler_tier.SCIP_HEAD_REF)
    try:
        return not subprocess.run(
            ["git", "--git-dir", str(checkout / ".git"), *ref],
            capture_output=True,
            env=auth_env(),
            timeout=settings.code_git_timeout_s,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return False


def someones_clone(checkout: Path, tier: str) -> bool:
    """Whether `checkout` is a repository that `tier` has no claim to: it is not fresh, and
    its marker names another tier or, with none, no Loom worker ever fetched into it. A
    directory with no `.git` directory of its own is not one. Reads only."""
    try:
        if not stat.S_ISDIR(os.lstat(checkout / ".git").st_mode) or fresh_checkout(checkout):
            return False
    except OSError:
        return False
    if mark := checkout_tier(checkout):
        return mark != tier
    return not _fetched_by_loom(checkout)


def unowned_sibling(cfg: RepoConfig, tier: str) -> str:
    """Why `tier` must not move the directory it has beside the entry's checkout, '' when it
    may. The entry that names a tier gives it that directory. For one only the tree calls
    for the name is no evidence that Loom made what is there, and a forced checkout would
    drop someone's edits. Run in a thread, before anything is written there."""
    if selected_by(cfg, tier, ()) or checkout_for(cfg, tier) == entry_checkout(cfg):
        return ""
    if not someones_clone(compiler_tier.tier_tree(cfg, tier), tier):
        return ""
    return f"a checkout the {tier} tier did not create: {_way_out(cfg, tier)}"


def own_checkout(cfg: RepoConfig, checkout: Path, tier: str, *, fresh: bool) -> None:
    """Decide, before _prepare_checkout or git touches it, whether the tier may take the
    checkout: it was fresh before this pass (`fresh`); or its marker names `tier`; or
    derived_checkout, for a tier the entry names. Whichever it is, no tree with an entry's
    path inside (`holds_entry_path`), which the clean would remove. Writes nothing. Anything
    else raises ToolOutputError with kind "permission", naming the checkout."""
    if holds_entry_path(cfg, checkout):
        raise ToolOutputError(
            f"'{checkout}': permission denied (it {HOLDS_ENTRY_PATH})", kind="permission"
        )
    if fresh or checkout_tier(checkout) == tier:
        return
    derived = derived_checkout(cfg, checkout, tier)
    if derived and selected_by(cfg, tier, ()):
        return
    way_out = f": {_way_out(cfg, tier)}" if derived else ""
    raise ToolOutputError(
        f"'{checkout}': permission denied (a checkout the {tier} tier did not create, "
        f"which it force-checks-out and cleans){way_out}",
        kind="permission",
    )


def mark_checkout(checkout: Path, tier: str) -> None:
    """The checkout's marker, written as a cache marker is (tier_caches.write_marker:
    whatever was at its path removed, mode 0600, never through a link at `.git`). The
    worker calls it after resolve_checkout (which initialized a fresh tree) and after
    every job."""
    tier_caches.write_marker(
        checkout / ".git",
        CHECKOUT_MARKER,
        tier,
        "Loom compiler-tier checkout: cleaned on every pass",
    )


async def move_checkout(checkout: Path, target: str, *, timeout_s: float) -> None:
    """The tree at `target` with nothing an earlier build left: `git checkout --force`,
    then `git clean -ffdxq`, each through compiler_tier.git. A clean that fails runs once
    more after tier_caches.make_dirs_writable(checkout) (a build can leave a directory
    without write permission); a second failure raises kind "permission" with
    _clean_refused's text."""
    await compiler_tier.git(checkout, "checkout", "--force", target, timeout_s=timeout_s)
    try:
        await compiler_tier.git(checkout, "clean", "-ffdxq", timeout_s=timeout_s)
        return
    except ToolOutputError:
        await asyncio.to_thread(tier_caches.make_dirs_writable, checkout)
    try:
        await compiler_tier.git(checkout, "clean", "-ffdxq", timeout_s=timeout_s)
    except ToolOutputError as e:
        raise ToolOutputError(_clean_refused(checkout, str(e)), kind="permission") from None


def _clean_refused(checkout: Path, text: str) -> str:
    """The second clean's failure, naming the checkout and the absolute path of the first
    path git could not remove (git prints it relative to the checkout; `.` when it names
    none), so the operator finds it without knowing which tier's tree it was."""
    found = _FAILED_TO_REMOVE.search(text)
    path = found.group(1) if found else "."
    return (
        f"git clean failed twice in the checkout {checkout}: '{checkout}/{path}': "
        "permission denied (the tier cannot remove it)"
    )
