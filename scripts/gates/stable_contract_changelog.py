"""The pull request gate on pinned contracts: a change to the schema of an op or route
that carries a contract names it in the changelog entry, and a contract rise takes the
Backward Incompatible Change category, says `contract N` and has its deprecation rows in
the newest release.

It compares `tests/unit/snapshots/stable_op_contracts.json` at the head of the pull
request and at its merge base with the base branch (`server.operations.stable_contracts`),
so a change the base branch made since the fork is not read as the pull request's. It
reads the changelog from the body as the release tooling does
(`scripts/release/prepare.py`), and `server/operations/deprecations.py` at the newest
final release tag below the merge base with `ast`, so it runs on a checkout with no
dependencies installed.

    PR_BODY="$(gh pr view --json body -q .body)" \\
        python scripts/gates/stable_contract_changelog.py --base origin/main --head HEAD
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.release.prepare import NO_ENTRY, UNCLASSIFIED, changelog  # noqa: E402
from server.operations.deprecations import Deprecation  # noqa: E402
from server.operations.stable_contracts import (  # noqa: E402
    DEPRECATIONS_FILE,
    ContractChange,
    bumped,
    check_bumps,
    diff_contract,
    entry_name,
    row_side,
    top_field,
)

SNAPSHOT = "tests/unit/snapshots/stable_op_contracts.json"
BREAKING = "Backward Incompatible Change"
# A final release's tag; a release candidate's (`v1.3.0-rc.1`) is not a release.
_FINAL_TAG = re.compile(r"v\d+\.\d+\.\d+")


class Git(Protocol):
    def show(self, rev: str, path: str) -> str | None:
        """The file at `path` in `rev`; None when `rev` has no such file."""
        ...

    def newest_tag(self, rev: str) -> str | None:
        """The newest final release tag merged into `rev`; None when there is none."""
        ...

    def merge_base(self, base: str, head: str) -> str:
        """The commit `head` forked from `base` at."""
        ...


class _Checkout:
    def __init__(self, repo: Path) -> None:
        self.repo = repo

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=False
        )

    def show(self, rev: str, path: str) -> str | None:
        out = self._git("show", f"{rev}:{path}")
        return out.stdout if out.returncode == 0 else None

    def newest_tag(self, rev: str) -> str | None:
        out = self._git("tag", "--merged", rev, "--sort=-v:refname", "--list", "v*")
        if out.returncode != 0:
            raise SystemExit(f"git tag --merged {rev}: {out.stderr.strip()}")
        return newest_final(out.stdout.split())

    def merge_base(self, base: str, head: str) -> str:
        out = self._git("merge-base", base, head)
        if out.returncode != 0:
            raise SystemExit(f"git merge-base {base} {head}: {out.stderr.strip()}")
        return out.stdout.strip()


def newest_final(tags: Iterable[str]) -> str | None:
    """The first final release tag of `tags`, listed newest first."""
    return next((tag for tag in tags if _FINAL_TAG.fullmatch(tag)), None)


def read_rows(source: str) -> list[Deprecation]:
    """The rows of a `deprecations.py` text, read with `ast`: each row is a call with
    literal arguments, so no build is imported. A text with no `DEPRECATIONS` tuple of such
    calls, or a row whose arguments are not a `Deprecation`'s, raises ValueError."""
    names = [f.name for f in dataclasses.fields(Deprecation)]
    for node in ast.parse(source).body:
        target = node.target if isinstance(node, ast.AnnAssign) else None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        if not (isinstance(target, ast.Name) and target.id == "DEPRECATIONS"):
            continue
        value = node.value
        if not isinstance(value, ast.Tuple | ast.List):
            raise ValueError("DEPRECATIONS is not a tuple of rows")
        rows = []
        for call in value.elts:
            if not isinstance(call, ast.Call):
                raise ValueError("a DEPRECATIONS row is not a call")
            args: dict[str, Any] = dict(
                zip(names, (ast.literal_eval(a) for a in call.args), strict=False)
            )
            args |= {k.arg: ast.literal_eval(k.value) for k in call.keywords if k.arg}
            try:
                rows.append(Deprecation(**args))
            except TypeError as e:
                raise ValueError(f"{ast.unparse(call)} is not a Deprecation row: {e}") from e
        return rows
    raise ValueError("no DEPRECATIONS assignment")


def _snapshot(text: str | None) -> dict[str, Any]:
    return json.loads(text) if text is not None else {"ops": {}, "routes": {}}


def check(base: str, head: str, body: str, git: Git) -> tuple[list[str], str]:
    """The gate's refusals, and what it found when there are none: `head` against the
    commit it forked from `base` at."""
    fork = git.merge_base(base, head)
    old, new = _snapshot(git.show(fork, SNAPSHOT)), _snapshot(git.show(head, SNAPSHOT))
    changes = diff_contract(old, new)
    rises = bumped(old, new)
    keys = sorted({c.key for c in changes} | rises.keys())
    if not keys:
        return [], "no stable contract change"
    errors: list[str] = []
    category, entry, _ = changelog(body)
    if category == UNCLASSIFIED or NO_ENTRY in category or not entry:
        errors.append(
            f"a stable contract change needs a changelog category with an entry (now: {category})"
        )
    errors += [
        f"the changelog entry names no `{entry_name(key)}`; a stable contract change names "
        "each op or route it changes"
        for key in keys
        if f"`{entry_name(key)}`" not in entry
    ]
    head_rows = git.show(head, DEPRECATIONS_FILE)
    try:
        rows = read_rows(head_rows) if head_rows is not None else []
    except (SyntaxError, ValueError) as e:
        errors.append(f"{DEPRECATIONS_FILE} at {head} cannot be read: {e}")
        rows = []
    if rises:
        announced = _announced(rises, changes, rows)
        errors += _released(fork, category, entry, rises, announced, git)
    errors += check_bumps(old, new, rows)
    return errors, "stable contract changes: " + ", ".join(entry_name(k) for k in keys)


def _announced(
    rises: Mapping[str, int], changes: Sequence[ContractChange], rows: Sequence[Deprecation]
) -> dict[str, set[tuple[str, str]]]:
    """For each rise, the fields a release must already announce, as (field, side): each
    one a breaking change touches, and each one a head row at the new contract names, so
    a meaning change with the same shape, which only its `changed` row shows, is held to
    the release too."""
    return {
        key: {
            (top_field(c.path), row_side(c.side))
            for c in changes
            if c.key == key and c.breaking and c.side
        }
        | {(r.field, r.side) for r in rows if r.op == entry_name(key) and r.contract == b}
        for key, b in rises.items()
    }


def _released(
    fork: str,
    category: str,
    entry: str,
    rises: Mapping[str, int],
    announced: Mapping[str, set[tuple[str, str]]],
    git: Git,
) -> list[str]:
    """Why each rise is not yet announced: its category and entry, and a row for each of
    its `announced` fields in the newest release below `fork`."""
    errors: list[str] = []
    for key, b in rises.items():
        if category != BREAKING or f"contract {b}" not in entry:
            errors.append(
                f"`{entry_name(key)}` contract {b}: a contract bump takes the {BREAKING} "
                f"category and says `contract {b}` in the entry"
            )
    tag = git.newest_tag(fork)
    if tag is None:
        return [
            *errors,
            "no release tag below the merge base; a bump needs a released deprecation row",
        ]
    text = git.show(tag, DEPRECATIONS_FILE)
    if text is None:
        return errors + [
            f"`{entry_name(key)}` contract {b}: {tag} carries no {DEPRECATIONS_FILE}; announce "
            "the change in a released deprecation row first"
            for key, b in rises.items()
        ]
    try:
        released = read_rows(text)
    except (SyntaxError, ValueError) as e:
        return [*errors, f"{DEPRECATIONS_FILE} at {tag} cannot be read: {e}"]
    for key, b in rises.items():
        for field, side in sorted(announced[key]):
            if not any(
                r.op == entry_name(key) and r.field == field and r.side == side for r in released
            ):
                errors.append(
                    f"`{entry_name(key)}` contract {b}: {field} has no deprecation row in "
                    f"{tag}; announce it a minor release ahead"
                )
    return errors


def main(argv: Sequence[str] | None = None, body: str | None = None, git: Git | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="the pull request's base commit")
    parser.add_argument("--head", required=True, help="the pull request's head commit")
    args = parser.parse_args(argv)
    errors, found = check(
        args.base,
        args.head,
        os.environ.get("PR_BODY", "") if body is None else body,
        git or _Checkout(ROOT),
    )
    for error in errors:
        print(error, file=sys.stderr)
    if not errors:
        print(found)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
