"""The contributor lab and HTTP contract workflows check out every tests/ module their jobs import.

Both jobs check out a sparse tree and load the unit conftest, and the wheel ships no
`tests` package: a `tests.*` import that the sparse checkout leaves out fails collection with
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


def _source(module: str, repo: Path) -> Path | None:
    base = repo.joinpath(*module.split("."))
    for path in (base.with_suffix(".py"), base / "__init__.py"):
        if path.is_file():
            return path
    return None


def _module(path: Path, repo: Path) -> str:
    parts = path.relative_to(repo).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _run_roots(job: dict, repo: Path) -> list[Path]:
    """The tests/ files a job's run steps name: a `tests.<mod>` module (`-p tests.unit.conftest`,
    `python -m unittest tests.contracts.test_ci_diagnostics`) and a `tests/` path, a directory
    standing for the test_*.py files under it. A module that is no file comes back as the
    `.py` file it would be, which `_job_roots` refuses."""
    roots: list[Path] = []
    for step in job["steps"]:
        for token in step.get("run", "").split():
            token = token.strip("\"'")
            if token.startswith("tests."):
                roots.append(
                    _source(token, repo) or repo.joinpath(*token.split(".")).with_suffix(".py")
                )
            elif token.startswith("tests/"):
                path = repo / token
                roots.extend(sorted(path.rglob("test_*.py")) if path.is_dir() else [path])
    return roots


def _with_conftests(roots: list[Path], repo: Path) -> list[Path]:
    """The roots and each conftest.py in their directories up to tests/, which pytest loads."""
    found = set(roots)
    for path in roots:
        for parent in path.relative_to(repo).parents:
            if parent.parts[:1] == ("tests",) and (repo / parent / "conftest.py").is_file():
                found.add(repo / parent / "conftest.py")
    return sorted(found)


def _job_roots(job: dict, repo: Path, run_elsewhere: list[Path]) -> list[Path]:
    """The files a job runs, with the conftests pytest loads for them: those its run steps
    name, and `run_elsewhere`, the files run by a script that one of its steps starts. A job
    that runs none, or runs a file that does not exist, fails the check."""
    roots = _run_roots(job, repo) + run_elsewhere
    assert roots, "no run step of the sparse checkout's job names a tests/ file"
    absent = [path.relative_to(repo).as_posix() for path in roots if not path.is_file()]
    assert not absent, f"the job runs files that do not exist: {absent}"
    return _with_conftests(roots, repo)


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


def _closure(roots: list[Path], repo: Path) -> dict[str, str]:
    """Each tests/ file the roots load, with its parent packages, mapped to why the job needs
    it: the job loads it, or the nearest file importing it does (a breadth-first walk)."""
    found: dict[str, str] = {}
    queue = deque((_module(path, repo), "loaded by the job") for path in roots)
    while queue:
        module, reason = queue.popleft()
        parts = module.split(".")
        if parts[0] != "tests":
            continue
        for depth in range(1, len(parts) + 1):
            name = ".".join(parts[:depth])
            path = _source(name, repo)
            if path is None:
                continue
            relative = path.relative_to(repo).as_posix()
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


def _lists(workflow: dict) -> dict[str, tuple[list[str], str, bool]]:
    """Each list that must carry a file: its location, its entries, how a line reads and
    whether it is the sparse checkout."""
    triggers = workflow[True]  # PyYAML reads a bare `on:` key as True.
    lists = {
        f"on.{event}.paths": (triggers[event]["paths"], "- {}", False)
        for event in ("pull_request", "push")
    }
    job_id, _, step = _sparse_checkout(workflow)
    where = f'jobs.{job_id} step "{step["name"]}" sparse-checkout'
    lists[where] = (step["with"]["sparse-checkout"].split(), "/{}", True)
    return lists


def _covered(path: str, entries: list[str], *, sparse: bool) -> bool:
    """Whether the entries carry the file. An entry matches the file itself or, ending in
    `/**`, every file under its directory. The sparse checkout reads patterns as gitignore
    does, from the repository root, so a bare `dir/` matches its files there; a path filter
    matches the whole path, so a bare `dir/` matches no file. The last matching entry wins,
    so a `!` entry after a match takes the file out again."""
    covered = False
    for entry in entries:
        pattern = entry.removeprefix("!")
        if sparse:
            pattern = pattern.removeprefix("/")
        if pattern.endswith("/**") or (sparse and pattern.endswith("/")):
            matches = path.startswith(pattern.removesuffix("**"))
        else:
            matches = path == pattern
        if matches:
            covered = not entry.startswith("!")
    return covered


def _missing(workflow: dict, needed: dict[str, str]) -> list[str]:
    """A line for each needed file a list leaves out: the list, the line to add and why."""
    return [
        f"  {where}: add `{line.format(path)}` ({reason})"
        for where, (entries, line, sparse) in _lists(workflow).items()
        for path, reason in sorted(needed.items())
        if not _covered(path, entries, sparse=sparse)
    ]


def _roots(name: str, workflow: dict) -> list[Path]:
    # The lab's run step starts dev/contributor-lab/bootstrap.sh, whose check.py runs `_TESTS`.
    run_elsewhere = _lab_tests() if name == _LAB else []
    return _job_roots(_sparse_checkout(workflow)[1], ROOT, run_elsewhere)


@pytest.mark.parametrize("name", _WORKFLOWS)
def test_the_sparse_checkout_and_path_filters_carry_every_imported_tests_module(
    name: str,
) -> None:
    """Fails when a tests/ module the job imports is missing from the sparse checkout or a
    path filter; the message names each file and the lines to add."""
    workflow = yaml.safe_load((ROOT / name).read_text())
    missing = _missing(workflow, _closure(_roots(name, workflow), ROOT))
    assert not missing, f"{name} leaves out tests/ modules its job imports:\n" + "\n".join(missing)


def _tree(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)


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
    carried = ["tests/__init__.py", "tests/conftest.py", "tests/plugin.py"]
    sparse = "\n".join([*("/" + path for path in carried), "/tests/suite/"])
    workflow = {
        True: {
            event: {"paths": [*carried, "tests/suite/**"]} for event in ("pull_request", "push")
        },
        "jobs": {
            "check": {
                "steps": [
                    {
                        "name": "Check out",
                        "uses": "actions/checkout@v7",
                        "with": {"sparse-checkout": sparse},
                    },
                    {"run": "pytest -p tests.plugin tests/suite -q"},
                ]
            }
        },
    }
    roots = _job_roots(workflow["jobs"]["check"], tmp_path, [])
    files = ("tests/conftest.py", "tests/plugin.py", "tests/suite/test_a.py")
    assert roots == [tmp_path / name for name in files]
    reason = "(imported by tests/suite/test_a.py)"
    assert _missing(workflow, _closure(roots, tmp_path)) == [
        f"  on.pull_request.paths: add `- tests/helper.py` {reason}",
        f"  on.push.paths: add `- tests/helper.py` {reason}",
        f'  jobs.check step "Check out" sparse-checkout: add `/tests/helper.py` {reason}',
    ]


@pytest.mark.parametrize(
    ("entries", "sparse", "covered"),
    [
        (["tests/a.py"], False, True),
        (["tests/**"], False, True),
        (["tests/"], False, False),
        (["tests/a"], False, False),
        (["tests/**", "!tests/a.py"], False, False),
        (["!tests/a.py", "tests/**"], False, True),
        (["/tests/a.py"], True, True),
        (["/tests/**"], True, True),
        (["/tests/"], True, True),
        (["/tests/a"], True, False),
        (["/tests/", "!/tests/a.py"], True, False),
        (["!/tests/a.py", "/tests/"], True, True),
    ],
)
def test_the_last_matching_entry_decides_whether_a_list_carries_a_file(
    entries: list[str], sparse: bool, covered: bool
) -> None:
    assert _covered("tests/a.py", entries, sparse=sparse) is covered


def test_a_job_whose_run_steps_name_no_tests_file_fails(tmp_path: Path) -> None:
    job = {"steps": [{"run": "python3 dev/check.py"}]}
    with pytest.raises(AssertionError, match="names a tests/ file"):
        _job_roots(job, tmp_path, [])


def test_a_root_that_is_no_file_fails_with_its_path(tmp_path: Path) -> None:
    _tree(tmp_path, {"tests/__init__.py": "", "tests/suite/test_a.py": ""})
    job = {"steps": [{"run": "pytest -p tests.gone tests/suite tests/moved.py"}]}
    with pytest.raises(AssertionError) as refused:
        _job_roots(job, tmp_path, [])
    assert "do not exist: ['tests/gone.py', 'tests/moved.py']" in str(refused.value)
