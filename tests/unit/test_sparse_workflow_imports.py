"""A workflow that runs tests/ files carries every scripts/ and tests/ module those import.

The contributor lab and HTTP contract jobs check out a sparse tree and load the unit
conftest, and the wheel ships no `scripts` or `tests` package: an import of a module of
either that the sparse checkout leaves out fails collection with ModuleNotFoundError. One
that a path filter leaves out lets a change to it skip the workflow, for those two and for
every workflow whose steps run pytest on tests/ files. A path filter carries a scripts/ file
that a step starts in the same way, with every scripts/ and tests/ module the script imports.
"""

from __future__ import annotations

import ast
import os
import re
from collections import deque
from collections.abc import Collection
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_DOCS_SITE = ".github/workflows/docs-site.yml"
_LAB = ".github/workflows/contributor-lab.yml"
# The workflows with a sparse checkout. The sparse checkout case holds their sparse list and
# their path filters, so the path filter rule leaves them to it.
_SPARSE = (_LAB, ".github/workflows/http-contract.yml")
# A job whose steps the path filter rule leaves out, as (workflow, job id), and why the
# workflow's filters need not carry what those steps load.
_EXEMPT = {
    (_DOCS_SITE, "indexnow"): (
        "the job runs on the ref of `main` only, which no run of a pull request with the "
        "default activity types has, and the one path filter is on `pull_request`: "
        "test_the_docs_site_job_that_submits_pages_runs_on_the_ref_of_main_alone holds all three"
    ),
    (".github/workflows/lite.yml", "integration"): (
        "the job runs on a manual dispatch only, which no path filter starts: "
        "test_the_integration_suite_on_lite_runs_on_a_manual_dispatch_alone in "
        "tests/unit/test_lite_workflow.py holds its `if:`"
    ),
}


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


def _run_steps(workflow: dict, job: dict) -> list[tuple[str, str]]:
    """Each run step of the job: its `run` text and the directory it runs in, from the
    repository root. That is the step's `working-directory`, else the job's default, else
    the workflow's, else the root itself."""
    defaults = [scope.get("defaults", {}).get("run", {}) for scope in (job, workflow)]
    steps = []
    for step in job.get("steps", []):
        if "run" in step:
            set_by = [scope for scope in (step, *defaults) if "working-directory" in scope]
            steps.append((step["run"], set_by[0]["working-directory"] if set_by else ""))
    return steps


def _run_roots(steps: list[tuple[str, str]], repo: Path) -> list[Path]:
    """The tests/ files that run steps name, each step as `_run_steps` gives it: a
    `tests.<mod>` module (`-p tests.unit.conftest`, `python -m unittest
    tests.contracts.test_ci_diagnostics`) and a `tests/` path, where a directory stands for
    the test_*.py files under it and a node id (`tests/x/test_a.py::test_case`) for its
    file. A name is read from the step's directory, so one that lands outside the
    repository's tests/ names none of its files. A module that is no file comes back as the
    `.py` file it would be, which `_existing` refuses."""
    roots: list[Path] = []
    for run, directory in steps:
        base = Path(os.path.normpath(repo / directory))
        for token in run.split():
            name = token.strip("\"'").partition("::")[0]
            if name.startswith("tests."):
                path = _source(name, base) or base.joinpath(*name.split(".")).with_suffix(".py")
            elif name.startswith("tests/"):
                path = base / name
            else:
                continue
            if path.is_relative_to(repo / "tests"):
                roots.extend(sorted(path.rglob("test_*.py")) if path.is_dir() else [path])
    return roots


def _started(steps: list[tuple[str, str]], repo: Path) -> list[tuple[Path, Path | None]]:
    """The scripts/ files that the words of run steps name, each step as `_run_steps` gives
    it, and for each the directory Python imports from first. Every word of a step is read,
    whichever command it follows. A word that starts with `scripts/` and ends in `.py` is a
    path from the step's directory and counts as a script started there, which imports from
    its own directory first; so does one handed to another command, such as the source of a
    `cp`, whose copy the step may start. A word that starts with `scripts.` and names a
    module of the repository, in a step that runs at its root, counts as a module started
    with `-m` (`python -m scripts.gates.fault_gate`), which imports from the root alone,
    given as None; so does one that an inline program imports (`from
    scripts.gates.fault_gate import main`), which loads the same files. A `scripts.` word
    that names no module is left out, where a path that is no file is kept for `_existing`
    to refuse: the words of any command are read, and such a word is also a key of another
    tool (`npm pkg get scripts.build`)."""
    started: list[tuple[Path, Path | None]] = []
    for run, directory in steps:
        base = Path(os.path.normpath(repo / directory))
        for token in run.split():
            name = token.strip("\"'")
            if name.startswith("scripts.") and base == repo and (path := _source(name, repo)):
                started.append((path, None))
            elif name.startswith("scripts/") and name.endswith(".py"):
                path = base / name
                if path.is_relative_to(repo / "scripts"):
                    started.append((path, path.parent))
    return started


def _with_conftests(roots: list[Path], repo: Path) -> list[Path]:
    """The roots and each conftest.py in their directories up to tests/, which pytest loads."""
    found = set(roots)
    for path in roots:
        for parent in path.relative_to(repo).parents:
            if parent.parts[:1] == ("tests",) and (repo / parent / "conftest.py").is_file():
                found.add(repo / parent / "conftest.py")
    return sorted(found)


def _existing(roots: list[Path], repo: Path, runner: str) -> None:
    """Fails with `runner`, the job or step that runs the roots, when one is no file."""
    absent = [path.relative_to(repo).as_posix() for path in roots if not path.is_file()]
    assert not absent, f"{runner} runs files that do not exist: {absent}"


def _job_roots(steps: list[tuple[str, str]], repo: Path, run_elsewhere: list[Path]) -> list[Path]:
    """The files a job runs, with the conftests pytest loads for them: those its run steps
    name, and `run_elsewhere`, the files run by a script that one of its steps starts. A job
    that runs none, or runs a file that does not exist, fails the check."""
    roots = _run_roots(steps, repo) + run_elsewhere
    assert roots, "no run step of the sparse checkout's job names a tests/ file"
    _existing(roots, repo, "the job")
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


def _closure(roots: list[Path], repo: Path, beside: Path | None = None) -> dict[str, str]:
    """Each scripts/ and tests/ file the roots load, with its parent packages, mapped to why
    the job needs it: the job loads it, or the nearest file importing it does (a
    breadth-first walk). `beside` is the directory of a root that Python starts by its path:
    it imports from there first, so the root has no parent package and a name found there
    is the file or the directory beside the root, where a directory with no `__init__.py`
    is a package too. A relative import in such a file has no package to resolve in: its
    name starts with a dot and is skipped."""
    found: dict[str, str] = {}
    queue = deque((_module(path, beside or repo), "loaded by the job") for path in roots)
    while queue:
        module, reason = queue.popleft()
        parts = module.split(".")
        if beside and parts[0] and ((beside / parts[0]).is_dir() or _source(parts[0], beside)):
            base = beside
        elif parts[0] in ("scripts", "tests"):
            base = repo
        else:
            continue
        for depth in range(1, len(parts) + 1):
            name = ".".join(parts[:depth])
            path = _source(name, base)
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


def _under(node: yaml.Node, key: str) -> yaml.Node:
    """The value of `key` in a mapping of the parsed document."""
    return next(value for name, value in node.value if name.value == key)


def _line(triggers: yaml.Node | None, event: str) -> str:
    """How the workflow's source writes an entry of the event's filter, with `{}` in the
    entry's place: `- {}` in a block list, `"{}",` in a flow list written over several lines
    and `"{}"` in one written on one line, each with the quotes of the filter's first entry.
    Two filters may differ in form. The filter is the `paths` of the event's key under
    `triggers`, the `on` node of the parsed document, so a key of the event's name
    elsewhere, such as an input of `workflow_dispatch` named `push`, is not taken for it.
    With no source, where `triggers` is None, the form is the block one."""
    if triggers is None:
        return "- {}"
    paths = _under(_under(triggers, event), "paths")
    quote = paths.value[0].style or ""
    entry = f"{quote}{{}}{quote}"
    if not paths.flow_style:
        return f"- {entry}"
    return entry + ("," if paths.end_mark.line > paths.start_mark.line else "")


def _triggers(workflow: dict) -> dict[str, dict]:
    """The workflow's triggers that are written with a body, where a filter is a key."""
    triggers = workflow.get(True, workflow.get("on"))  # PyYAML reads a bare `on:` key as True.
    if not isinstance(triggers, dict):
        return {}
    return {event: body for event, body in triggers.items() if isinstance(body, dict)}


def _where(events: list[str]) -> str:
    """The location of a filter: the trigger that writes its list, with the triggers that
    repeat the list by an alias."""
    first, *aliases = (f"on.{event}.paths" for event in events)
    return first + (f" (aliased by {', '.join(aliases)})" if aliases else "")


def _filters(workflow: dict, text: str = "") -> dict[str, tuple[list[str], str, bool]]:
    """Each path filter of the workflow, on whichever trigger holds one (pull_request,
    pull_request_target and push take `paths`): its location, its entries, how a line reads
    in `text`, the workflow's source, and False for no sparse checkout. A trigger without a
    filter runs on every change and has no list to hold. A list that a later trigger repeats
    by an alias, of the list or of the whole trigger, the latter also through a merge key, is
    one filter at the trigger that writes it: the source has one place for a line. The source
    is parsed once for the forms of all its filters, and not at all for a workflow with none."""
    held: dict[int, tuple[list[str], list[str]]] = {}
    for event, body in _triggers(workflow).items():
        if body.get("paths"):
            # An alias gives its trigger the list object of the anchor.
            _, events = held.setdefault(id(body["paths"]), (body["paths"], []))
            events.append(event)
    triggers = _under(yaml.compose(text, Loader=yaml.SafeLoader), "on") if text and held else None
    return {
        _where(events): (entries, _line(triggers, events[0]), False)
        for entries, events in held.values()
    }


def _lists(workflow: dict) -> dict[str, tuple[list[str], str, bool]]:
    """Each list that must carry a file: its location, its entries, how a line reads and
    whether it is the sparse checkout."""
    lists = _filters(workflow)
    job_id, _, step = _sparse_checkout(workflow)
    where = f'jobs.{job_id} step "{step["name"]}" sparse-checkout'
    lists[where] = (step["with"]["sparse-checkout"].split(), "/{}", True)
    return lists


def _modelled(entry: str, *, sparse: bool) -> bool:
    """Whether `_covered` reads the entry as the trigger or the checkout does. A path filter
    entry may hold `*` and close with `/**`, after a leading `!`. An entry of the sparse list
    may hold `*` and close with `/` or `/**`, and has a `/` before its last character: git
    matches one without at every depth. It has no leading `!`: git lets an entry that matches
    the file decide before one that matches a directory above it, whichever is written last."""
    if sparse:
        if entry.startswith("!") or "/" not in entry[:-1]:
            return False
        entry = entry.removeprefix("/")
    body = entry.removeprefix("!").removesuffix("/**")
    return "**" not in body and not set(body) & set("?[]\\" if sparse else "?+[]\\")


def _ignoring(workflow: dict) -> list[str]:
    """The location of each `paths-ignore` filter of the workflow."""
    return [
        f"on.{event}.paths-ignore"
        for event, body in _triggers(workflow).items()
        if "paths-ignore" in body
    ]


def _readable(name: str, workflow: dict, lists: dict[str, tuple[list[str], str, bool]]) -> None:
    """Fails with the workflow's name on what `_covered` would misread: a `paths-ignore`
    filter, which names the changes that skip the workflow, and an entry `_modelled`
    refuses."""
    ignoring = ", ".join(_ignoring(workflow))
    assert not ignoring, (
        f"{name}: the rule does not read {ignoring}: name what the workflow runs for in `paths`"
    )
    unread = [
        f"  {where}: {entry}"
        for where, (entries, _, sparse) in lists.items()
        for entry in entries
        if not _modelled(entry, sparse=sparse)
    ]
    assert not unread, (
        f"{name}: the rule does not read these entries (`_modelled` names the forms it "
        "reads):\n" + "\n".join(unread)
    )


def _covered(path: str, entries: list[str], *, sparse: bool) -> bool:
    """Whether the entries carry the file, for entries `_modelled` accepts. An entry matches
    the file itself or, ending in `/**`, every file under its directory; a `*` elsewhere in
    it matches any characters but `/`. The sparse checkout reads patterns as gitignore does,
    from the repository root, and one that matches a directory carries the files under it,
    so a bare `dir/` matches its files there; a path filter matches the whole path, so a
    bare `dir/` matches no file. The last matching entry wins, so in a path filter a `!`
    entry after a match takes the file out again."""
    covered = False
    for entry in entries:
        pattern = entry.removeprefix("!")
        if sparse:
            pattern = pattern.removeprefix("/")
        under = pattern.endswith(("/**", "/") if sparse else "/**")
        stem = pattern.removesuffix("**").removesuffix("/") if under else pattern
        segments = "[^/]*".join(map(re.escape, stem.split("*")))
        if re.fullmatch(segments + ("/.*" if under else "(/.*)?" if sparse else ""), path):
            covered = not entry.startswith("!")
    return covered


def _missing(lists: dict[str, tuple[list[str], str, bool]], needed: dict[str, str]) -> list[str]:
    """A line for each needed file a list leaves out: the list, the line to add and why."""
    return [
        f"  {where}: add `{line.format(path)}` ({reason})"
        for where, (entries, line, sparse) in lists.items()
        for path, reason in sorted(needed.items())
        if not _covered(path, entries, sparse=sparse)
    ]


@pytest.mark.parametrize("name", _SPARSE)
def test_the_sparse_checkout_and_path_filters_carry_every_imported_module(
    name: str,
) -> None:
    """Fails when a scripts/ or tests/ module the job imports is missing from the sparse
    checkout or a path filter; the message names each file and the lines to add."""
    workflow = yaml.safe_load((ROOT / name).read_text())
    _, job, _ = _sparse_checkout(workflow)
    # The lab's run step starts dev/contributor-lab/bootstrap.sh, which runs check.py's `_TESTS`.
    roots = _job_roots(_run_steps(workflow, job), ROOT, _lab_tests() if name == _LAB else [])
    lists = _lists(workflow)
    _readable(name, workflow, lists)
    missing = _missing(lists, _closure(roots, ROOT))
    assert not missing, f"{name} leaves out modules its job imports:\n" + "\n".join(missing)


def _job_steps(workflow: dict, jobs: Collection[str], *, only: bool) -> list[tuple[str, str]]:
    """The run steps of the workflow's jobs: with `only` those of the jobs `jobs` names, else
    those of every other job."""
    return [
        step
        for job_id, job in workflow["jobs"].items()
        if (job_id in jobs) is only
        for step in _run_steps(workflow, job)
    ]


def _left_out(
    name: str, repo: Path, jobs: Collection[str] = (), *, only: bool = False
) -> list[str]:
    """A line for each file that the steps of the workflow `name` load and one of its path
    filters leaves out; none for a workflow with no filter, or whose steps name no file the
    rule reads. The steps load the tests/ files of their pytest sessions and the scripts
    they start, each with the scripts/ and tests/ modules it imports. They are the steps
    `_job_steps` gives for `jobs` and `only`. A step that names a file that does not exist
    fails the check, as does a filter `_readable` refuses.

    The rule reads the `tests/` paths and `tests.` modules a pytest step writes in its `run`
    text, and the `scripts/` paths ending in `.py` and `scripts.` modules any run step
    writes. It does not read: a bare `pytest` or `pytest tests`; a path written another way
    (`./tests/...`, behind a variable, by its path inside a container such as
    `/src/scripts/...`); a name that comes from a matrix value or a variable; pytest or a
    script started by a make target, a shell script, a composite action or a called
    workflow; a `working-directory` written as an expression; a `pytest_plugins` string; an
    import by name at run time; a file a script reads and a process it starts, pytest
    included; a module reached through one outside scripts/ and tests/."""
    text = (repo / name).read_text()
    workflow = yaml.safe_load(text)
    filters = _filters(workflow, text)
    if not filters and not _ignoring(workflow):
        return []
    steps = _job_steps(workflow, jobs, only=only)
    # A pytest step names its tests/ files also where it starts pytest inside a container.
    roots = _run_roots([(run, directory) for run, directory in steps if "pytest" in run], repo)
    scripts = _started(steps, repo)
    if not roots and not scripts:
        return []
    _readable(name, workflow, filters)
    _existing(roots, repo, f"{name}: a pytest step")
    _existing([script for script, _ in scripts], repo, f"{name}: a run step")
    needed = _closure(_with_conftests(roots, repo), repo)
    for script, beside in scripts:
        loaded = _closure([script], repo, beside)
        needed |= {path: reason for path, reason in loaded.items() if path not in needed}
    return _missing(filters, needed)


def _unheld(repo: Path, exempt: dict[tuple[str, str], str]) -> list[str]:
    """What the path filter rule refuses under `repo`: a workflow outside `_SPARSE` whose
    filters leave out a file its steps load, with the lines to add, read without the jobs
    `exempt` names; and an exempt job whose steps leave none out."""
    workflows = sorted((repo / ".github/workflows").glob("*.y*ml"))
    refused = []
    for name in (path.relative_to(repo).as_posix() for path in workflows):
        jobs = {job for workflow, job in exempt if workflow == name}
        if name not in _SPARSE and (lines := _left_out(name, repo, jobs)):
            refused.append(f"{name} leaves out files its steps load:\n" + "\n".join(lines))
    for (name, job), reason in exempt.items():
        if not (repo / name).is_file() or not _left_out(name, repo, {job}, only=True):
            refused.append(
                f"{name}: the steps of job `{job}` leave out no file: remove it from _EXEMPT "
                f"({reason})"
            )
    return refused


def test_a_path_filter_carries_every_module_the_workflows_pytest_steps_and_scripts_import() -> None:
    """Fails when a workflow with a path filter runs pytest on tests/ files or starts a
    scripts/ file and the filter leaves out a module those import (the message names each
    file and the line to add), and when a job in `_EXEMPT` leaves none out."""
    refused = _unheld(ROOT, _EXEMPT)
    assert not refused, "\n".join(refused)


def test_the_docs_site_job_that_submits_pages_runs_on_the_ref_of_main_alone() -> None:
    """What the job's entry in `_EXEMPT` rests on. The job runs for the ref
    `refs/heads/main`, and the workflow's one path filter is on `pull_request` with its
    default activity types, whose runs have the ref `refs/pull/<number>/merge`: no run that
    a path filter starts runs the job. Fails when the job's `if:` changes, when another
    trigger takes a path filter, or when the pull request trigger names its activity types."""
    workflow = yaml.safe_load((ROOT / _DOCS_SITE).read_text())
    assert workflow["jobs"]["indexnow"]["if"] == "github.ref == 'refs/heads/main'"
    assert list(_filters(workflow)) == ["on.pull_request.paths"]
    assert "types" not in _triggers(workflow)["pull_request"]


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
    roots = _job_roots(_run_steps(workflow, workflow["jobs"]["check"]), tmp_path, [])
    files = ("tests/conftest.py", "tests/plugin.py", "tests/suite/test_a.py")
    assert roots == [tmp_path / name for name in files]
    reason = "(imported by tests/suite/test_a.py)"
    assert _missing(_lists(workflow), _closure(roots, tmp_path)) == [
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
        (["tests/a*"], False, True),
        (["tests/*.py"], False, True),
        (["tests/b*"], False, False),
        (["tests*"], False, False),
        (["tes*/**"], False, True),
        (["tests/**", "!tes*/**"], False, False),
        (["/tests/a.py"], True, True),
        (["/tests/**"], True, True),
        (["/tests/"], True, True),
        (["/tests/a"], True, False),
        (["/tes*"], True, True),
        (["/tes*/"], True, True),
        (["/tests/a*/"], True, False),
    ],
)
def test_the_last_matching_entry_decides_whether_a_list_carries_a_file(
    entries: list[str], sparse: bool, covered: bool
) -> None:
    assert _covered("tests/a.py", entries, sparse=sparse) is covered


@pytest.mark.parametrize(
    "entry",
    [
        "!/tests/a.py",
        "tests/",
        "conftest.py",
        "/**",
        "/tests/**/a.py",
        "/tests/?.py",
        "/tests/[ab].py",
        "/tests/a\\.py",
    ],
)
def test_a_sparse_checkout_entry_the_rule_does_not_read_fails_with_the_workflow_and_the_entry(
    entry: str,
) -> None:
    checkout = {
        "name": "Check out",
        "uses": "actions/checkout@v7",
        "with": {"sparse-checkout": f"/tests/\n{entry}"},
    }
    workflow = {"jobs": {"check": {"steps": [checkout]}}}
    with pytest.raises(AssertionError) as refused:
        _readable("lab.yml", workflow, _lists(workflow))
    first, second = str(refused.value).splitlines()[:2]
    assert first.startswith("lab.yml: the rule does not read these entries")
    assert second.strip() == f'jobs.check step "Check out" sparse-checkout: {entry}'


def test_a_negated_path_filter_entry_and_a_plus_in_a_sparse_entry_are_read() -> None:
    """Fails when `_readable` refuses a path filter for a `!` entry of a form `_modelled`
    reads, or a sparse list for a `+`, or when `_covered` reads that `+` as more than
    itself: git reads the character as itself, where a path filter reads it as a repeat of
    the one before it."""
    checkout = {
        "name": "Check out",
        "uses": "actions/checkout@v7",
        "with": {"sparse-checkout": "/tests/a+.py"},
    }
    workflow = {
        True: {"push": {"paths": ["tests/**", "!tests/b.py"]}},
        "jobs": {"check": {"steps": [checkout]}},
    }
    lists = _lists(workflow)
    _readable("lab.yml", workflow, lists)
    carried = {
        path: [_covered(path, entries, sparse=sparse) for entries, _, sparse in lists.values()]
        for path in ("tests/a+.py", "tests/b.py", "tests/aa.py")
    }
    assert carried == {
        "tests/a+.py": [True, True],
        "tests/b.py": [False, False],
        "tests/aa.py": [True, False],
    }


def test_a_job_whose_run_steps_name_no_tests_file_fails(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="names a tests/ file"):
        _job_roots([("python3 dev/check.py", "")], tmp_path, [])


def test_a_root_that_is_no_file_fails_with_its_path(tmp_path: Path) -> None:
    _tree(tmp_path, {"tests/__init__.py": "", "tests/suite/test_a.py": ""})
    steps = [("pytest -p tests.gone tests/suite tests/moved.py", "")]
    with pytest.raises(AssertionError) as refused:
        _job_roots(steps, tmp_path, [])
    assert "do not exist: ['tests/gone.py', 'tests/moved.py']" in str(refused.value)


_SUITE = {
    "tests/__init__.py": "",
    "tests/conftest.py": "",
    "tests/helper.py": "",
    "tests/other.py": "",
    "tests/tool.py": "from tests import other\n",
    "tests/suite/test_a.py": "from tests.helper import x\n",
}
# A pytest session inside a container, behind a filter in each list form; the script of the
# second step imports tests/other.py, which no pytest session loads.
_FILTERED = """\
on:
  pull_request:
    paths: [
        "tests/__init__.py",
        "tests/conftest.py",{flow}
        "tests/suite/**",
      ]
  push:
    branches: [main]
    paths:
      - tests/__init__.py
      - tests/conftest.py{block}
      - tests/suite/test_*.py
  schedule:
    - cron: "17 3 * * *"
jobs:
  image:
    steps:
      - run: |
          docker run --rm image python \\
            -m pytest -q tests/suite/test_a.py
      - run: python tests/tool.py
"""
_SHORT = _FILTERED.format(flow="", block="")
_COMPLETE = _FILTERED.format(flow='\n        "tests/helper.py",', block="\n      - tests/helper.py")


def test_a_path_filter_that_leaves_out_an_imported_module_is_reported_in_its_list_form(
    tmp_path: Path,
) -> None:
    _tree(tmp_path, {**_SUITE, ".github/workflows/image.yml": _SHORT})
    reason = "(imported by tests/suite/test_a.py)"
    assert _unheld(tmp_path, {}) == [
        ".github/workflows/image.yml leaves out files its steps load:\n"
        f'  on.pull_request.paths: add `"tests/helper.py",` {reason}\n'
        f"  on.push.paths: add `- tests/helper.py` {reason}"
    ]
    _tree(tmp_path, {".github/workflows/image.yml": _COMPLETE})
    assert _unheld(tmp_path, {}) == []


_CHECK = ".github/workflows/check.yml"
_PYTEST = "pytest -q tests/suite/test_a.py"


def _on(event: str, *entries: str, key: str = "paths") -> str:
    """A trigger with a filter of the entries, as `_one_step` takes it."""
    return f"\n  {event}:\n    {key}:" + "".join(f"\n      - {entry}" for entry in entries)


def _one_step(on: str, run: str) -> str:
    return f"on:{on}\njobs:\n  check:\n    steps:\n      - run: {run}\n"


def _refusal(name: str, *adds: str) -> list[str]:
    """What `_unheld` answers for one workflow whose filters leave out tests/helper.py, which
    tests/suite/test_a.py imports: each of `adds` is a filter and the line to add to it."""
    lines = [f"  {add} (imported by tests/suite/test_a.py)" for add in adds]
    return [f"{name} leaves out files its steps load:\n" + "\n".join(lines)]


_SDK = _on("push", "sdk/**")
# The entries that carry what the step of `_PYTEST` loads but tests/helper.py, and the step
# behind a push filter of them.
_BUT_HELPER = ("tests/__init__.py", "tests/conftest.py", "tests/suite/**")
_STEP = _one_step(_on("push", *_BUT_HELPER), _PYTEST)
_ADD_TO_PUSH = "on.push.paths: add `- tests/helper.py`"


@pytest.mark.parametrize(
    "workflow",
    [
        pytest.param(_one_step("\n  schedule:\n    - cron: 17 3 * * *", _PYTEST), id="a schedule"),
        pytest.param(_one_step(" [push, pull_request]", _PYTEST), id="a list of triggers"),
        pytest.param(_one_step("\n  push:\n    branches: [main]", _PYTEST), id="branches only"),
        pytest.param(_one_step(_SDK, "pytest -q sdk/tests"), id="pytest on other files"),
        pytest.param(_one_step(_SDK, "python -m unittest tests.suite.test_a"), id="unittest"),
        pytest.param(f"on:{_SDK}\njobs:\n  called:\n    uses: ./x.yml\n", id="no steps"),
        pytest.param(
            _one_step(_on("push", "docs/**", key="paths-ignore"), "pytest -q sdk/tests"),
            id="paths-ignore and pytest on other files",
        ),
        pytest.param(
            _one_step(_on("push", "'**'"), "pytest -q sdk/tests"),
            id="an entry the rule does not read and pytest on other files",
        ),
    ],
)
def test_a_workflow_with_no_path_filter_or_no_pytest_step_on_a_tests_file_is_not_held(
    tmp_path: Path, workflow: str
) -> None:
    _tree(tmp_path, {**_SUITE, ".github/workflows/check.yml": workflow})
    assert _unheld(tmp_path, {}) == []


def _stale(name: str, job: str) -> str:
    remove = "remove it from _EXEMPT (its reason)"
    return f"{name}: the steps of job `{job}` leave out no file: {remove}"


def test_an_exempt_job_is_refused_once_its_steps_leave_nothing_out(tmp_path: Path) -> None:
    name = ".github/workflows/image.yml"
    _tree(tmp_path, {**_SUITE, name: _SHORT})
    assert _unheld(tmp_path, {(name, "image"): "its reason"}) == []
    _tree(tmp_path, {name: _COMPLETE})
    assert _unheld(tmp_path, {(name, "image"): "its reason"}) == [_stale(name, "image")]
    # A job the workflow does not have, and a workflow that is no file.
    assert _unheld(tmp_path, {(name, "gone"): "its reason"}) == [_stale(name, "gone")]
    assert _unheld(tmp_path, {(_CHECK, "image"): "its reason"}) == [_stale(_CHECK, "image")]


# The step of job `manual` imports tests/helper.py and that of job `check` tests/other.py.
_TWO_JOBS = """\
on:
  pull_request:
    paths:
      - tests/__init__.py
      - tests/conftest.py
      - tests/suite/**{added}
jobs:
  manual:
    if: github.event_name == 'workflow_dispatch'
    steps:
      - run: pytest -q tests/suite/test_a.py
  check:
    steps:
      - run: pytest -q tests/suite/test_b.py
"""


def test_an_exemption_leaves_out_the_steps_of_its_job_alone(tmp_path: Path) -> None:
    exempt = {(_CHECK, "manual"): "its reason"}
    suite = {**_SUITE, "tests/suite/test_b.py": "from tests import other\n"}
    _tree(tmp_path, {**suite, _CHECK: _TWO_JOBS.format(added="")})
    assert _unheld(tmp_path, exempt) == [
        f"{_CHECK} leaves out files its steps load:\n"
        "  on.pull_request.paths: add `- tests/other.py` (imported by tests/suite/test_b.py)"
    ]
    _tree(tmp_path, {_CHECK: _TWO_JOBS.format(added="\n      - tests/other.py")})
    assert _unheld(tmp_path, exempt) == []
    _tree(tmp_path, {_CHECK: _TWO_JOBS.format(added="\n      - tests/*.py")})
    assert _unheld(tmp_path, exempt) == [_stale(_CHECK, "manual")]


def test_a_pytest_step_on_a_file_that_does_not_exist_fails_with_the_workflows_name(
    tmp_path: Path,
) -> None:
    _tree(tmp_path, {**_SUITE, _CHECK: _one_step(_SDK, "pytest -q tests/suite/test_gone.py")})
    with pytest.raises(AssertionError) as refused:
        _unheld(tmp_path, {})
    absent = "a pytest step runs files that do not exist: ['tests/suite/test_gone.py']"
    assert f"{_CHECK}: {absent}" in str(refused.value)


@pytest.mark.parametrize(
    "entry",
    [
        "!**/conftest.py",
        "tests/**/test_a.py",
        "**",
        "tests/suite/test_?.py",
        "tests/suite/test_[ab].py",
        "tests/suite/test_a+.py",
        "tests/suite/test_a\\.py",
    ],
)
def test_a_path_filter_entry_the_rule_does_not_read_fails_with_the_workflow_and_the_entry(
    tmp_path: Path, entry: str
) -> None:
    on = _on("push", "tests/**", f"'{entry}'")
    _tree(tmp_path, {**_SUITE, _CHECK: _one_step(on, _PYTEST)})
    with pytest.raises(AssertionError) as refused:
        _unheld(tmp_path, {})
    first, second = str(refused.value).splitlines()[:2]
    assert first.startswith(f"{_CHECK}: the rule does not read these entries")
    assert second.strip() == f"on.push.paths: {entry}"


def test_a_paths_ignore_filter_fails_with_the_workflows_name(tmp_path: Path) -> None:
    on = _on("push", "docs/**", key="paths-ignore")
    _tree(tmp_path, {**_SUITE, _CHECK: _one_step(on, _PYTEST)})
    with pytest.raises(AssertionError) as refused:
        _unheld(tmp_path, {})
    assert str(refused.value).startswith(f"{_CHECK}: the rule does not read on.push.paths-ignore:")


def test_a_filter_on_a_trigger_other_than_pull_request_and_push_is_held(tmp_path: Path) -> None:
    on = _on("pull_request_target", *_BUT_HELPER)
    _tree(tmp_path, {**_SUITE, _CHECK: _one_step(on, _PYTEST)})
    assert _unheld(tmp_path, {}) == _refusal(
        _CHECK, "on.pull_request_target.paths: add `- tests/helper.py`"
    )


def test_a_node_id_is_read_as_its_file(tmp_path: Path) -> None:
    run = f"{_PYTEST}::test_case 'tests/suite/test_a.py::test_other'"
    _tree(tmp_path, {**_SUITE, _CHECK: _one_step(_on("push", *_BUT_HELPER), run)})
    assert _unheld(tmp_path, {}) == _refusal(_CHECK, _ADD_TO_PUSH)


_DEFAULT = "defaults:\n{0}  run:\n{0}    working-directory: {1}\n"


def _in(step: str = "", job: str = "", workflow: str = "") -> str:
    """`_STEP` with a `working-directory` on its step, as its job's default and as the
    workflow's default, where each is given."""
    text = _STEP + (f"        working-directory: {step}\n" if step else "")
    if job:
        text = text.replace("    steps:", "    " + _DEFAULT.format("    ", job) + "    steps:")
    return text + (_DEFAULT.format("", workflow) if workflow else "")


@pytest.mark.parametrize(
    "workflow",
    [
        pytest.param(_in(step="plugin"), id="the step's own"),
        pytest.param(_in(job="plugin"), id="the job's default"),
        pytest.param(_in(workflow="plugin"), id="the workflow's default"),
        pytest.param(_in(step="${{ runner.temp }}"), id="an expression"),
    ],
)
def test_a_pytest_step_in_another_directory_names_no_tests_file_of_the_repository(
    tmp_path: Path, workflow: str
) -> None:
    _tree(tmp_path, {**_SUITE, "plugin/tests/suite/test_a.py": "", _CHECK: workflow})
    assert _unheld(tmp_path, {}) == []


@pytest.mark.parametrize(
    "workflow",
    [
        pytest.param(_in(step=".", job="plugin"), id="the step's own before the job's default"),
        pytest.param(_in(job=".", workflow="plugin"), id="the job's default before the workflow's"),
        pytest.param(_in(step="plugin/.."), id="a path back to the root"),
    ],
)
def test_a_pytest_step_whose_directory_is_the_repository_root_is_read(
    tmp_path: Path, workflow: str
) -> None:
    _tree(tmp_path, {**_SUITE, "plugin/tests/suite/test_a.py": "", _CHECK: workflow})
    assert _unheld(tmp_path, {}) == _refusal(_CHECK, _ADD_TO_PUSH)


# Three filters of one workflow, each in a form of its own: a flow list on one line, a block
# list whose first entry carries a comment, and a flow list over several lines.
_FORMS = """\
on:
  pull_request:
    paths: ["tests/__init__.py", "tests/conftest.py", "tests/suite/**"]
  push:
    paths:
      - tests/__init__.py # the package
      - tests/conftest.py
      - tests/suite/**
  pull_request_target:
    paths: [
        "tests/__init__.py",
        "tests/conftest.py",
        "tests/suite/**",
      ]
jobs:
  check:
    steps:
      - run: pytest -q tests/suite/test_a.py
"""


def _block_in(quote: str) -> str:
    """`_STEP` with each entry of its filter, a block list, in the quote."""
    entries = (f"{quote}{entry}{quote}" for entry in _BUT_HELPER)
    return _one_step(_on("push", *entries), _PYTEST)


@pytest.mark.parametrize(
    ("workflow", "adds"),
    [
        pytest.param(
            _FORMS,
            (
                'on.pull_request.paths: add `"tests/helper.py"`',
                _ADD_TO_PUSH,
                'on.pull_request_target.paths: add `"tests/helper.py",`',
            ),
            id="two flow lists and an unquoted block list, each in its own form",
        ),
        pytest.param(
            _block_in('"'),
            ('on.push.paths: add `- "tests/helper.py"`',),
            id="a block list in double quotes",
        ),
        pytest.param(
            _block_in("'"),
            ("on.push.paths: add `- 'tests/helper.py'`",),
            id="a block list in single quotes",
        ),
    ],
)
def test_a_line_to_add_is_written_in_the_form_of_its_own_filter(
    tmp_path: Path, workflow: str, adds: tuple[str, ...]
) -> None:
    _tree(tmp_path, {**_SUITE, _CHECK: workflow})
    assert _unheld(tmp_path, {}) == _refusal(_CHECK, *adds)


# A filter written as a flow list on one line under the first trigger, as `_one_step` takes
# it: `{0}` and `{1}` take an anchor on the trigger and on the list. Then a trigger that
# repeats the list by its alias.
_FLOW = '["tests/__init__.py", "tests/conftest.py", "tests/suite/**"]'
_ANCHORED = "\n  pull_request:{0}\n    paths:{1} " + _FLOW
_ON_LIST = _ANCHORED.format("", " &carried")
_ON_TRIGGER = _ANCHORED.format(" &filtered", "")
_ALIAS = "\n  {0}:\n    paths: *carried"
_BY_PUSH = "on.pull_request.paths (aliased by on.push.paths)"


@pytest.mark.parametrize(
    ("on", "where"),
    [
        pytest.param(_ON_LIST + _ALIAS.format("push"), _BY_PUSH, id="the list"),
        pytest.param(_ON_TRIGGER + "\n  push: *filtered", _BY_PUSH, id="the whole trigger"),
        pytest.param(
            _ON_TRIGGER + "\n  push: {<<: *filtered, branches: [main]}",
            _BY_PUSH,
            id="the whole trigger, through a merge key",
        ),
        pytest.param(
            _ON_LIST + _ALIAS.format("pull_request_target") + _ALIAS.format("push"),
            "on.pull_request.paths (aliased by on.pull_request_target.paths, on.push.paths)",
            id="the list, by two triggers",
        ),
    ],
)
def test_a_filter_repeated_by_an_alias_is_one_list_with_one_line_to_add(
    tmp_path: Path, on: str, where: str
) -> None:
    """Fails when the rule asks for a line under a trigger that holds an alias, where the
    source has no list to take one, or forms the line from the text under that trigger and
    not from the list the alias names. A trigger that takes the list through a merge key has
    no `paths` key in the source: the form is read under the trigger that writes the list."""
    _tree(tmp_path, {**_SUITE, _CHECK: _one_step(on, _PYTEST)})
    assert _unheld(tmp_path, {}) == _refusal(_CHECK, f'{where}: add `"tests/helper.py"`')


def test_a_filter_repeated_by_an_alias_is_one_list_beside_a_sparse_checkout() -> None:
    """The sparse checkout case reads the filters with no source. Fails when a filter that a
    second trigger aliases is two lists there, each asked for the line."""
    workflow = yaml.safe_load(_one_step(_ON_LIST + _ALIAS.format("push"), _PYTEST))
    checkout = {
        "name": "Check out",
        "uses": "actions/checkout@v7",
        "with": {"sparse-checkout": "/tests/"},
    }
    workflow["jobs"]["check"]["steps"].insert(0, checkout)
    lists = _lists(workflow)
    assert list(lists) == [_BY_PUSH, 'jobs.check step "Check out" sparse-checkout']
    reason = "imported by tests/suite/test_a.py"
    assert _missing(lists, {"tests/helper.py": reason}) == [
        f"  {_BY_PUSH}: add `- tests/helper.py` ({reason})"
    ]


def test_an_entry_the_rule_does_not_read_in_an_aliased_filter_is_refused_once(
    tmp_path: Path,
) -> None:
    """Fails when the refusal names the entry under each trigger that holds the list."""
    on = "\n  pull_request:\n    paths: &carried ['tests/**', '**']" + _ALIAS.format("push")
    _tree(tmp_path, {**_SUITE, _CHECK: _one_step(on, _PYTEST)})
    with pytest.raises(AssertionError) as refused:
        _unheld(tmp_path, {})
    lines = [line.strip() for line in str(refused.value).splitlines()]
    assert [line for line in lines if line.endswith(": **")] == [f"{_BY_PUSH}: **"]


# An input of `workflow_dispatch` named as the trigger written below it.
_INPUT = """\
on:
  workflow_dispatch:
    inputs:
      push:
        description: Whether the run publishes
  push:
    paths: ["tests/__init__.py", "tests/conftest.py", "tests/suite/**"]
jobs:
  check:
    steps:
      - run: pytest -q tests/suite/test_a.py
"""


def test_a_key_named_as_a_trigger_elsewhere_is_not_taken_for_the_triggers_filter(
    tmp_path: Path,
) -> None:
    """Fails when the line to add to the `push` filter is formed from the lines under an
    input named `push`, which gives the block form for a filter written as a flow list."""
    _tree(tmp_path, {**_SUITE, _CHECK: _INPUT})
    assert _unheld(tmp_path, {}) == _refusal(_CHECK, 'on.push.paths: add `"tests/helper.py"`')


# A gate that imports the file beside it and a tests/ module; the file beside it imports a
# scripts/ module by its package, and one by a relative import that resolves in no package
# when the file is found by its bare name.
_GATE = {
    "scripts/__init__.py": "",
    "scripts/shared.py": "",
    "scripts/gate/__init__.py": "",
    "scripts/gate/smoke.py": "import scenario\nfrom tests.helper import x\n",
    "scripts/gate/scenario.py": "from scripts import shared\nfrom . import late\n",
    "scripts/gate/late.py": "",
    "tests/__init__.py": "",
    "tests/helper.py": "",
}
_SMOKE = "scripts/gate/smoke.py"
_BY_PATH = f"python {_SMOKE} --quick"
_FROM_SMOKE = dict.fromkeys(("tests/__init__.py", "tests/helper.py"), f"imported by {_SMOKE}")
# What a filter of the gate alone leaves out of what the gate loads: started by its path,
# and as a module.
_LOADED_BY_PATH = {
    "scripts/__init__.py": "imported by scripts/gate/scenario.py",
    "scripts/gate/scenario.py": f"imported by {_SMOKE}",
    "scripts/shared.py": "imported by scripts/gate/scenario.py",
    **_FROM_SMOKE,
}
_LOADED_AS_MODULE = {
    "scripts/__init__.py": "loaded by the job",
    "scripts/gate/__init__.py": "loaded by the job",
    **_FROM_SMOKE,
}


def _asked(left_out: dict[str, str]) -> list[str]:
    """What `_unheld` answers for `_CHECK` when its `push` filter leaves out the files of
    `left_out`, each mapped to why a step loads it."""
    lines = [f"  on.push.paths: add `- {path}` ({reason})" for path, reason in left_out.items()]
    return [f"{_CHECK} leaves out files its steps load:\n" + "\n".join(lines)]


@pytest.mark.parametrize(
    ("run", "left_out"),
    [
        pytest.param(
            _BY_PATH,
            _LOADED_BY_PATH,
            id="by its path, with the file beside it and no parent package",
        ),
        pytest.param(
            "python -m scripts.gate.smoke",
            _LOADED_AS_MODULE,
            id="as a module, with its parent packages and no file beside it",
        ),
        pytest.param(
            'python -c "from scripts.gate.smoke import main; main()"',
            _LOADED_AS_MODULE,
            id="imported by an inline program, read as the module",
        ),
        pytest.param(
            f'cp {_SMOKE} "$RUNNER_TEMP/gate.py"',
            _LOADED_BY_PATH,
            id="handed to another command, read as started by its path",
        ),
    ],
)
def test_a_path_filter_carries_what_a_script_a_step_starts_imports(
    tmp_path: Path, run: str, left_out: dict[str, str]
) -> None:
    _tree(tmp_path, {**_GATE, _CHECK: _one_step(_on("push", _SMOKE), run)})
    assert _unheld(tmp_path, {}) == _asked(left_out)
    assert _unheld(tmp_path, {(_CHECK, "check"): "its reason"}) == []
    _tree(tmp_path, {_CHECK: _one_step(_on("push", "scripts/**", "tests/*.py"), run)})
    assert _unheld(tmp_path, {}) == []
    assert _unheld(tmp_path, {(_CHECK, "check"): "its reason"}) == [_stale(_CHECK, "check")]


def test_a_path_filter_carries_the_scripts_modules_a_pytest_session_imports(
    tmp_path: Path,
) -> None:
    """Fails when the walk from the files of a pytest step stops at tests/: a test file that
    imports a scripts/ module loads its parent packages and what it imports in turn."""
    test = {"tests/suite/test_a.py": "from scripts.gate import scenario\n"}
    _tree(tmp_path, {**_GATE, **test, _CHECK: _one_step(_on("push", "tests/**"), _PYTEST)})
    by_test = "imported by tests/suite/test_a.py"
    by_scenario = "imported by scripts/gate/scenario.py"
    assert _unheld(tmp_path, {}) == _asked(
        {
            "scripts/__init__.py": by_test,
            "scripts/gate/__init__.py": by_test,
            "scripts/gate/late.py": by_scenario,
            "scripts/gate/scenario.py": by_test,
            "scripts/shared.py": by_scenario,
        }
    )


def test_a_script_started_by_its_path_imports_from_a_directory_beside_it(tmp_path: Path) -> None:
    """Python reads a directory beside the script as a package also when it holds no
    `__init__.py`. Fails when only a file beside the script is found there."""
    beside = {
        _SMOKE: "from parts import wheel\n",
        "scripts/gate/parts/wheel.py": "from tests import helper\n",
    }
    _tree(tmp_path, {**_GATE, **beside, _CHECK: _one_step(_on("push", _SMOKE), _BY_PATH)})
    by_wheel = "imported by scripts/gate/parts/wheel.py"
    assert _unheld(tmp_path, {}) == _asked(
        {
            "scripts/gate/parts/wheel.py": f"imported by {_SMOKE}",
            "tests/__init__.py": by_wheel,
            "tests/helper.py": by_wheel,
        }
    )


@pytest.mark.parametrize(
    "workflow",
    [
        pytest.param(_one_step("\n  schedule:\n    - cron: 17 3 * * *", _BY_PATH), id="no filter"),
        pytest.param(
            _one_step(_on("push", _SMOKE), _BY_PATH) + "        working-directory: plugin\n",
            id="a step in another directory",
        ),
        pytest.param(
            _one_step(_on("push", _SMOKE), "python -m scripts.gate.smoke")
            + "        working-directory: plugin\n",
            id="a module in another directory",
        ),
        pytest.param(_one_step(_on("push", _SMOKE), f"bash ./{_SMOKE}"), id="another spelling"),
    ],
)
def test_a_script_the_rule_does_not_read_is_not_held(tmp_path: Path, workflow: str) -> None:
    _tree(tmp_path, {**_GATE, f"plugin/{_SMOKE}": "", _CHECK: workflow})
    assert _unheld(tmp_path, {}) == []


def test_a_word_under_scripts_that_names_no_module_is_left_out(tmp_path: Path) -> None:
    """The words of any command are read, and a dotted word that starts with `scripts.` is
    also a key of another tool. One that names no module of the repository is left out and
    fails no check, where a `scripts/` path ending in `.py` that is no file fails it."""
    workflow = _one_step(_on("push", _SMOKE), "npm pkg get scripts.build")
    _tree(tmp_path, {**_GATE, _CHECK: workflow})
    assert _unheld(tmp_path, {}) == []


def test_a_step_that_starts_a_script_that_does_not_exist_fails_with_the_workflows_name(
    tmp_path: Path,
) -> None:
    workflow = _one_step(_on("push", "scripts/**"), "python scripts/gone.py")
    _tree(tmp_path, {**_GATE, _CHECK: workflow})
    with pytest.raises(AssertionError) as refused:
        _unheld(tmp_path, {})
    absent = "a run step runs files that do not exist: ['scripts/gone.py']"
    assert f"{_CHECK}: {absent}" in str(refused.value)
