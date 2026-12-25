"""The pull request gate on pinned contracts: a change to the schema of an op or route
that carries a contract names it in the changelog entry, and a contract rise takes the
Backward Incompatible Change category, says `contract N` and has its deprecation rows in
the newest release.

It compares `tests/unit/snapshots/stable_op_contracts.json` at the base and the head of
the pull request (`server.operations.stable_contracts`), reads the changelog from the body
as the release tooling does (`scripts/release/prepare.py`), and reads
`server/operations/deprecations.py` at the newest release tag with `ast`, so it runs on a
checkout with no dependencies installed.

With `--check-base-requests` it also validates each request of
`sdk/testdata/stable_op_vectors.json` at the base, one per field of each pinned op, with
the input models of the build checked out, which must be the head: a request an SDK a
release behind sends is still taken. That check imports the build, so it needs the project
installed.

    PR_BODY="$(gh pr view --json body -q .body)" \\
        python scripts/gates/stable_contract_changelog.py --base origin/main --head HEAD
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.release.prepare import NO_ENTRY, UNCLASSIFIED, changelog  # noqa: E402
from server.operations.deprecations import Deprecation  # noqa: E402
from server.operations.stable_contracts import (  # noqa: E402
    bumped,
    check_bumps,
    diff_contract,
    entry_name,
    row_side,
    top_field,
)

SNAPSHOT = "tests/unit/snapshots/stable_op_contracts.json"
VECTORS = "sdk/testdata/stable_op_vectors.json"
DEPRECATIONS = "server/operations/deprecations.py"
BREAKING = "Backward Incompatible Change"


class Git(Protocol):
    def show(self, rev: str, path: str) -> str | None:
        """The file at `path` in `rev`; None when `rev` has no such file."""
        ...

    def newest_tag(self, rev: str) -> str | None:
        """The newest release tag (`v*`) merged into `rev`; None when there is none."""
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
        tags = out.stdout.split()
        return tags[0] if tags else None


def read_rows(source: str) -> list[Deprecation]:
    """The rows of a `deprecations.py` text, read with `ast`: each row is a call with
    literal arguments, so no build is imported. A text with no `DEPRECATIONS` tuple of such
    calls raises ValueError."""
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
            rows.append(Deprecation(**args))
        return rows
    raise ValueError("no DEPRECATIONS assignment")


def _snapshot(text: str | None) -> dict[str, Any]:
    return json.loads(text) if text is not None else {"ops": {}, "routes": {}}


def check(base: str, head: str, body: str, git: Git) -> tuple[list[str], str]:
    """The gate's refusals, and what it found when there are none."""
    old, new = _snapshot(git.show(base, SNAPSHOT)), _snapshot(git.show(head, SNAPSHOT))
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
    if rises:
        errors += _released(base, category, entry, rises, changes, git)
    head_rows = git.show(head, DEPRECATIONS)
    try:
        rows = read_rows(head_rows) if head_rows is not None else []
    except (SyntaxError, ValueError) as e:
        errors.append(f"{DEPRECATIONS} at {head} cannot be read: {e}")
        rows = []
    errors += check_bumps(old, new, rows)
    return errors, "stable contract changes: " + ", ".join(entry_name(k) for k in keys)


def _released(
    base: str,
    category: str,
    entry: str,
    rises: dict[str, int],
    changes: Sequence[Any],
    git: Git,
) -> list[str]:
    """Why each rise is not yet announced: its category and entry, and a row for each
    field its breaking changes touch in the newest release below `base`."""
    errors: list[str] = []
    for key, b in rises.items():
        if category != BREAKING or f"contract {b}" not in entry:
            errors.append(
                f"`{entry_name(key)}` contract {b}: a contract bump takes the {BREAKING} "
                f"category and says `contract {b}` in the entry"
            )
    tag = git.newest_tag(base)
    if tag is None:
        return [
            *errors,
            "no release tag below the merge base; a bump needs a released deprecation row",
        ]
    text = git.show(tag, DEPRECATIONS)
    if text is None:
        return errors + [
            f"`{entry_name(key)}` contract {b}: {tag} carries no {DEPRECATIONS}; announce the "
            "change in a released deprecation row first"
            for key, b in rises.items()
        ]
    try:
        released = read_rows(text)
    except (SyntaxError, ValueError) as e:
        return [*errors, f"{DEPRECATIONS} at {tag} cannot be read: {e}"]
    for key, b in rises.items():
        fields = {
            (top_field(c.path), row_side(c.side))
            for c in changes
            if c.key == key and c.breaking and c.side
        }
        for field, side in sorted(fields):
            if not any(
                r.op == entry_name(key) and r.field == field and r.side == side for r in released
            ):
                errors.append(
                    f"`{entry_name(key)}` contract {b}: {field} has no deprecation row in "
                    f"{tag}; announce it a minor release ahead"
                )
    return errors


def base_request_errors(base: str, git: Git) -> list[str]:
    """Each request of the stable-op vectors at `base` that the input model of the build
    checked out refuses, sent beside the vectors' identity; none when `base` has no
    vectors."""
    text = git.show(base, VECTORS)
    if text is None:
        return []
    from pydantic import ValidationError

    from scripts.codegen.contract_vectors import IDENTITY
    from server.operations.registry import ALL_OPERATIONS

    ops = {op.name: op for op in ALL_OPERATIONS}
    errors: list[str] = []
    for vector in json.loads(text)["ops"]:
        name = vector["op"]
        for request in vector["requests"]:
            refused = f"base request of {name} (field {request['field']}) is refused by this build"
            op = ops.get(name)
            if op is None:
                errors.append(f"{refused}: it serves no {name}")
                continue
            try:
                op.input_model.model_validate({**IDENTITY, **request["body"]})
            except ValidationError as e:
                why = "; ".join(
                    f"{'.'.join(str(part) for part in error['loc']) or 'body'}: {error['msg']}"
                    for error in e.errors()
                )
                errors.append(f"{refused}: {why}")
    return errors


def main(argv: Sequence[str] | None = None, body: str | None = None, git: Git | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="the pull request's base commit")
    parser.add_argument("--head", required=True, help="the pull request's head commit")
    parser.add_argument(
        "--check-base-requests",
        action="store_true",
        help="also validate the base's stable-op vectors with the build checked out",
    )
    args = parser.parse_args(argv)
    git = git or _Checkout(ROOT)
    errors, found = check(
        args.base,
        args.head,
        os.environ.get("PR_BODY", "") if body is None else body,
        git,
    )
    if args.check_base_requests:
        errors += base_request_errors(args.base, git)
    for error in errors:
        print(error, file=sys.stderr)
    if not errors:
        print(found)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
