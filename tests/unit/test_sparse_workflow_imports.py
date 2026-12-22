"""The contributor lab and HTTP contract workflows check out every tests/ module their jobs import.

Both jobs check out a sparse tree and load the unit conftest, and the wheel ships only
`server`: a `tests.*` import that the sparse checkout leaves out fails collection with
ModuleNotFoundError, and one that a path filter leaves out lets a change to it skip the job.
"""

from __future__ import annotations

import ast
from collections import deque
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_LAB = ".github/workflows/contributor-lab.yml"
_WORKFLOWS = (_LAB, ".github/workflows/http-contract.yml")


def _lab_tests() -> list[Path]:
    """The test files `dev/contributor-lab/check.py` runs (`_TESTS`)."""
    tree = ast.parse((ROOT / "dev/contributor-lab/check.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "_TESTS" for target in node.targets
        ):
            return [ROOT / test for test in sorted(ast.literal_eval(node.value).values())]
    raise AssertionError("dev/contributor-lab/check.py no longer assigns _TESTS")


def _source(module: str, root: Path) -> Path | None:
    base = root.joinpath(*module.split("."))
    for path in (base.with_suffix(".py"), base / "__init__.py"):
        if path.is_file():
            return path
    return None


def _module(path: Path, root: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _run_roots(job: dict, root: Path) -> list[Path]:
    """The tests/ files a job's run steps name: a `tests.<mod>` module (`-p tests.unit.conftest`,
    `python -m unittest tests.contracts.test_ci_diagnostics`) and a `tests/` path, a directory
    standing for the test_*.py files under it. A module that is no file comes back as a path
    that does not exist, which `_with_conftests` refuses."""
    roots: list[Path] = []
    for step in job["steps"]:
        for token in step.get("run", "").split():
            token = token.strip("\"'")
            if token.startswith("tests."):
                roots.append(_source(token, root) or root / token)
            elif token.startswith("tests/"):
                path = root / token
                roots.extend(sorted(path.rglob("test_*.py")) if path.is_dir() else [path])
    return roots


def _with_conftests(roots: list[Path], root: Path) -> list[Path]:
    """The roots and each conftest.py in their directories up to tests/, which pytest loads."""
    absent = [path for path in roots if not path.is_file()]
    assert not absent, f"the job runs files that do not exist: {absent}"
    found = set(roots)
    for path in roots:
        for parent in path.relative_to(root).parents:
            if parent.parts[:1] == ("tests",) and (root / parent / "conftest.py").is_file():
                found.add(root / parent / "conftest.py")
    return sorted(found)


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


def _closure(roots: list[Path], root: Path) -> dict[str, str]:
    """Each tests/ file the roots load, with its parent packages, mapped to why the job needs
    it: the job loads it, or the nearest file importing it does (a breadth-first walk)."""
    found: dict[str, str] = {}
    queue = deque((_module(path, root), "loaded by the job") for path in roots)
    while queue:
        module, reason = queue.popleft()
        parts = module.split(".")
        if parts[0] != "tests":
            continue
        for depth in range(1, len(parts) + 1):
            name = ".".join(parts[:depth])
            path = _source(name, root)
            if path is None:
                continue
            relative = path.relative_to(root).as_posix()
            if relative not in found:
                found[relative] = reason
                imports = sorted(_imported(name, path))
                queue.extend((child, f"imported by {relative}") for child in imports)
    return found


def _sparse_checkout(workflow: dict) -> tuple[str, dict, dict]:
    """The id of the job that checks out a sparse tree, the job and its checkout step."""
    found = [
        (job_id, job, step)
        for job_id, job in workflow["jobs"].items()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("actions/checkout@")
        and "sparse-checkout" in step.get("with", {})
    ]
    assert len(found) == 1, f"expected one sparse checkout, found {len(found)}"
    return found[0]


def _lists(workflow: dict) -> dict[str, tuple[list[str], str]]:
    """Each list that must carry a file: its location, its entries and how a line reads."""
    triggers = workflow[True]  # PyYAML reads a bare `on:` key as True.
    lists = {
        f"on.{event}.paths": (list(triggers[event]["paths"]), "- {}")
        for event in ("pull_request", "push")
    }
    job_id, _, step = _sparse_checkout(workflow)
    where = f'jobs.{job_id} step "{step["name"]}" sparse-checkout'
    lists[where] = (step["with"]["sparse-checkout"].split(), "/{}")
    return lists


def _covered(path: str, entries: list[str]) -> bool:
    """Whether the entries carry the file. An entry matches the file or a directory holding it
    (`dir/`, `dir/**`), and the last matching entry wins, so a `!` entry after it takes the
    file out again, as in a sparse checkout and a path filter."""
    covered = False
    for entry in entries:
        pattern = entry.removeprefix("!").removeprefix("/").removesuffix("**")
        if path == pattern or (pattern.endswith("/") and path.startswith(pattern)):
            covered = not entry.startswith("!")
    return covered


def _missing(workflow: dict, needed: dict[str, str]) -> list[str]:
    """A line for each needed file a list leaves out: the list, the line to add and why."""
    return [
        f"  {where}: add `{line.format(path)}` ({reason})"
        for where, (entries, line) in _lists(workflow).items()
        for path, reason in sorted(needed.items())
        if not _covered(path, entries)
    ]


def _roots(name: str, workflow: dict) -> list[Path]:
    roots = _run_roots(_sparse_checkout(workflow)[1], ROOT)
    if name == _LAB:
        # Its run step starts dev/contributor-lab/bootstrap.sh, whose check.py runs these.
        roots += _lab_tests()
    assert roots, f"{name}: no run step of the sparse checkout's job names a tests/ file"
    return _with_conftests(roots, ROOT)


@pytest.mark.parametrize("name", _WORKFLOWS)
def test_the_sparse_checkout_and_path_filters_carry_every_imported_tests_module(
    name: str,
) -> None:
    """Fails when a tests/ module the job imports is missing from the sparse checkout or a
    path filter; the message names each file and the lines to add."""
    workflow = yaml.safe_load((ROOT / name).read_text())
    missing = _missing(workflow, _closure(_roots(name, workflow), ROOT))
    assert not missing, f"{name} leaves out tests/ modules its job imports:\n" + "\n".join(missing)


def _tree(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def test_relative_imports_resolve_from_a_package_root(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "tests/__init__.py": "",
            "tests/helper.py": "def f():\n    from tests import late\n",
            "tests/late.py": "",
            "tests/pkg/__init__.py": "from . import sibling\n",
            "tests/pkg/sibling.py": "from ..helper import f\nfrom .. import other\n",
            "tests/other.py": "import server.core\n",
        },
    )
    needed = _closure([tmp_path / "tests/pkg/__init__.py"], tmp_path)
    assert needed == {
        "tests/__init__.py": "loaded by the job",
        "tests/pkg/__init__.py": "loaded by the job",
        "tests/pkg/sibling.py": "imported by tests/pkg/__init__.py",
        "tests/helper.py": "imported by tests/pkg/sibling.py",
        "tests/other.py": "imported by tests/pkg/sibling.py",
        "tests/late.py": "imported by tests/helper.py",
    }


def test_a_file_a_list_leaves_out_is_reported_with_its_importer(tmp_path: Path) -> None:
    _tree(
        tmp_path,
        {
            "tests/__init__.py": "",
            "tests/conftest.py": "",
            "tests/plugin.py": "",
            "tests/helper.py": "",
            "tests/suite/test_a.py": "from tests.helper import x\n",
        },
    )
    carried = ["tests/__init__.py", "tests/conftest.py", "tests/plugin.py", "tests/suite/"]
    workflow = {
        True: {event: {"paths": carried} for event in ("pull_request", "push")},
        "jobs": {
            "check": {
                "steps": [
                    {
                        "name": "Check out",
                        "uses": "actions/checkout@v7",
                        "with": {"sparse-checkout": "\n".join("/" + path for path in carried)},
                    },
                    {"run": "pytest -p tests.plugin tests/suite -q"},
                ]
            }
        },
    }
    roots = _with_conftests(_run_roots(workflow["jobs"]["check"], tmp_path), tmp_path)
    files = ("tests/conftest.py", "tests/plugin.py", "tests/suite/test_a.py")
    assert roots == [tmp_path / name for name in files]
    reason = "(imported by tests/suite/test_a.py)"
    assert _missing(workflow, _closure(roots, tmp_path)) == [
        f"  on.pull_request.paths: add `- tests/helper.py` {reason}",
        f"  on.push.paths: add `- tests/helper.py` {reason}",
        f'  jobs.check step "Check out" sparse-checkout: add `/tests/helper.py` {reason}',
    ]


@pytest.mark.parametrize(
    ("entries", "covered"),
    [
        (["tests/**"], True),
        (["/tests/"], True),
        (["tests/a"], False),
        (["tests/**", "!tests/a.py"], False),
        (["/tests/", "!/tests/a.py"], False),
        (["!tests/a.py", "tests/**"], True),
    ],
)
def test_the_last_matching_entry_decides_whether_a_list_carries_a_file(
    entries: list[str], covered: bool
) -> None:
    assert _covered("tests/a.py", entries) is covered
