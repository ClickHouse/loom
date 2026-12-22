"""The contributor lab and HTTP contract workflows check out every tests/ module their jobs import.

Both jobs check out a sparse tree and load the unit conftest, and the wheel ships only
`server`: a `tests.*` import that the sparse checkout leaves out fails collection with
ModuleNotFoundError, and one that a path filter leaves out lets a change to it skip the job.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_CONFTESTS = ("tests/conftest.py", "tests/unit/conftest.py")


def _lab_roots() -> list[str]:
    """The conftests and the test files `dev/contributor-lab/check.py` runs (`_TESTS`)."""
    tree = ast.parse((ROOT / "dev/contributor-lab/check.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "_TESTS" for target in node.targets
        ):
            return [*_CONFTESTS, *sorted(ast.literal_eval(node.value).values())]
    raise AssertionError("dev/contributor-lab/check.py no longer assigns _TESTS")


def _contract_roots() -> list[str]:
    """The conftests and every file in tests/contracts, which the job's steps run or load."""
    contracts = sorted((ROOT / "tests/contracts").glob("*.py"))
    return [*_CONFTESTS, *(path.relative_to(ROOT).as_posix() for path in contracts)]


_WORKFLOWS = {
    ".github/workflows/contributor-lab.yml": _lab_roots,
    ".github/workflows/http-contract.yml": _contract_roots,
}


def _source(module: str) -> Path | None:
    base = ROOT.joinpath(*module.split("."))
    for path in (base.with_suffix(".py"), base / "__init__.py"):
        if path.is_file():
            return path
    return None


def _imported(module: str, path: Path) -> set[str]:
    """Every module name a file imports, at any depth: conftest fixtures import in their body."""
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.rsplit(".", node.level - 1)[0]
                base = f"{anchor}.{base}" if base else anchor
            names.add(base)
            # `from tests import _loop_state` imports a module; a name that is no file is skipped.
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def _closure(roots: list[str]) -> dict[str, str]:
    """Each tests/ file the roots load, with its parent packages, mapped to why the job needs it."""
    missing = [root for root in roots if not (ROOT / root).is_file()]
    assert not missing, f"the job runs files that do not exist: {missing}"
    found: dict[str, str] = {}
    queue = [(root.removesuffix(".py").replace("/", "."), "loaded by the job") for root in roots]
    while queue:
        module, reason = queue.pop()
        parts = module.split(".")
        if parts[0] != "tests":
            continue
        for depth in range(1, len(parts) + 1):
            name = ".".join(parts[:depth])
            path = _source(name)
            if path is None:
                continue
            relative = path.relative_to(ROOT).as_posix()
            if relative not in found:
                found[relative] = reason
                imports = _imported(name, path)
                queue.extend((child, f"imported by {relative}") for child in imports)
    return found


def _covered(path: str, entries: list[str]) -> bool:
    """Whether an entry names the file or a directory holding it (`dir/` or `dir/**`)."""
    for entry in entries:
        entry = entry.removesuffix("**")
        if path == entry or (entry.endswith("/") and path.startswith(entry)):
            return True
    return False


def _lists(workflow: dict) -> dict[str, tuple[list[str], str]]:
    """Each list that must carry a file: its location, its entries and the line format."""
    triggers = workflow.get("on", workflow.get(True))
    lists = {
        f"on.{event}.paths": (list(triggers[event]["paths"]), "- {}")
        for event in ("pull_request", "push")
    }
    checkouts = [
        (job_id, step)
        for job_id, job in workflow["jobs"].items()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/checkout@")
        and "sparse-checkout" in step.get("with", {})
    ]
    assert len(checkouts) == 1, f"expected one sparse checkout, found {len(checkouts)}"
    ((job_id, step),) = checkouts
    entries = [line.removeprefix("/") for line in step["with"]["sparse-checkout"].split()]
    where = f'jobs.{job_id} step "{step["name"]}" sparse-checkout'
    lists[where] = (entries, "/{}")
    return lists


@pytest.mark.parametrize("name", sorted(_WORKFLOWS))
def test_the_sparse_checkout_and_path_filters_carry_every_imported_tests_module(
    name: str,
) -> None:
    """Fails when a tests/ module the job imports is missing from the sparse checkout or a
    path filter; the message names each file and the lines to add."""
    workflow = yaml.safe_load((ROOT / name).read_text())
    needed = _closure(_WORKFLOWS[name]())
    missing = []
    for where, (entries, line) in _lists(workflow).items():
        for path, reason in sorted(needed.items()):
            if not _covered(path, entries):
                missing.append(f"  {where}: add `{line.format(path)}` ({reason})")
    assert not missing, f"{name} leaves out tests/ modules its job imports:\n" + "\n".join(missing)
