"""Runs one session of a long task in a container and adds its row to a sessions file.

    python3 bench/issue_fix_long/run.py image
    python3 bench/issue_fix_long/run.py session --task python__mypy-21528 --arm none --out runs
    python3 bench/issue_fix_long/run.py settings >> .env      # then start the Loom stack
    python3 bench/issue_fix_long/run.py index --task python__mypy-21528
    python3 bench/issue_fix_long/run.py session --task python__mypy-21528 --arm loom --out runs \
        --network dev_default --loom-token-file tokens/python__mypy-21528.txt
    python3 bench/issue_fix_long/by_task.py runs/sessions.tsv

`image` builds the sandbox (the Dockerfile beside this file). `session` makes a container from it,
checks the task's repository out at its base commit as one commit, installs it, closes the code
hosts to the container, gives the agent the bug report and one hour, and keeps the agent's stream,
its patch and one row of sessions.tsv under --out. `--dry-run` stops before the agent: it spends
nothing and proves the checkout and the install. A session spends model money.

Arm `loom` is the same session with this repository's plugin loaded and two of its switches off
(conversation capture and the working-memory note), against the Loom server --loom-url names, as
the container reaches it: by default the `loom` service of the Docker network --network names.
The server holds the task's repository indexed at its base commit, and the token of
--loom-token-file reads that code namespace and no other task's. A session whose stream does not
show the plugin and its tools gets no row, and neither does one whose stream ends without the
agent's bill (the hour ran out, or the key was refused).

The model key is read from the file --api-key-file names (default: the ANTHROPIC_API_KEY of this
process). It and the Loom token are handed to the agent's process only: they are in no command
line and no file of --out.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
IMAGE = "loom-issue-fix-long"
MODEL = "claude-sonnet-5-5"
WALL_CAP_S = 60 * 60
COLUMNS = (
    "task repository arm repetition dollars wall_seconds answered_requests graded resolved".split()
)
CODE_HOSTS = (
    "github.com api.github.com raw.githubusercontent.com codeload.github.com gist.github.com "
    "objects.githubusercontent.com patch-diff.githubusercontent.com gitlab.com bitbucket.org"
)
ORG = "dev"  # the org a stack from this repository runs as
MASTER = ("python/mypy", "sympy/sympy")  # the repositories whose main branch has that name
# pip's arguments in the checkout, by repository: the package and what its own tests import.
INSTALL = {
    "astropy/astropy": "-e .[test]",
    # black's test plugin reads a setting pytest 9.2 warns about, and black fails on a warning
    "psf/black": "-e .[d,jupyter] --group tests 'pytest<9.2'",
    "pydata/xarray": "-e . pytest-mypy-plugins pytest-asyncio pytest-timeout pytest-env "
    "pytest-xdist hypothesis dask[array,dataframe,distributed] netCDF4 h5netcdf[h5py] zarr cftime "
    "scipy bottleneck flox",
    "pylint-dev/pylint": "-r requirements_test_min.txt",
    "python/mypy": "-e . -r test-requirements.txt",
    "sympy/sympy": "-e .[dev]",
}


def docker(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], text=True, capture_output=True, **kwargs)


def sh(name: str, script: str, user: str = "agent", cwd: str = "/work") -> str:
    done = docker("exec", "--user", user, "--workdir", cwd, name, "sh", "-ec", script)
    if done.returncode:
        sys.exit(f"{name}: `{script[:80]}` failed\n{done.stdout[-2000:]}{done.stderr[-2000:]}")
    return done.stdout


def tasks() -> list[dict[str, Any]]:
    """The 23 long tasks with their base commits; the timeline's list holds the commits."""
    listed = json.loads((HERE.parent / "issue_fix_timeline/tasks.json").read_text(encoding="utf-8"))
    long_ids = {t["id"] for t in json.loads((HERE / "tasks.json").read_text(encoding="utf-8"))}
    return [t for t in listed if t["id"] in long_ids]


def task_of(task_id: str) -> dict[str, Any]:
    found = [t for t in tasks() if t["id"] == task_id]
    if not found:
        sys.exit(f"{task_id} is not one of the 23 long tasks of {HERE / 'tasks.json'}")
    return found[0]


def code_namespace(task: dict[str, Any]) -> str:
    return "code-" + task["id"].lower().replace("__", "-")


def branch(task: dict[str, Any]) -> str:
    return "master" if task["repository"] in MASTER else "main"


def settings() -> str:
    """The lines a Loom stack's .env needs for the 23 tasks: one code namespace and one clone a
    task, nothing that moves an index off its commit, and the local embedder."""
    entries = [
        {
            "org": ORG,
            "namespace": code_namespace(t),
            "repo": t["repository"],
            "git_branch": branch(t),
            "git_dir": f"var/code_repos/{code_namespace(t)}.git",
            "public": True,
        }
        for t in tasks()
    ]
    off = "INGEST SCIP_DELTA SCIP_TS_DELTA SCIP_PY_DELTA SCIP_GO_DELTA SCIP_JVM_DELTA".split()
    lines = [f"LOOM_CODE_REPOS_JSON={json.dumps(entries, separators=(',', ':'))}"]
    lines += [f"LOOM_CODE_{name}_ENABLED=false" for name in off]
    # The embedder the image carries: an index needs a real one, and this one costs nothing.
    return "\n".join([*lines, "LOOM_EMBEDDING_MODEL=local", "LOOM_EMBEDDING_DIM=384"])


def index(args: argparse.Namespace) -> None:
    """One task's repository indexed at its base commit in the server container --server names,
    from a clone that ends at that commit, and a token that reads it."""
    task = task_of(args.task)
    name, base = code_namespace(task), task["base_commit"]
    git = f"git -C /app/var/code_repos/{name}.git"
    cut = (
        f"{git} for-each-ref --format='delete %(refname)' | {git} update-ref --stdin"
        f" && {git} update-ref refs/heads/{branch(task)} {base}"
        f" && {git} reflog expire --expire=now --all && {git} gc --prune=now -q"
    )
    scope = ["--org", ORG, "--namespace", name]
    for command in (
        ["loom", "code", "init", *scope],
        ["sh", "-ec", cut],
        ["loom", "code", "backfill", *scope, "--commit", base, "--embed"],
    ):
        if subprocess.run(["docker", "exec", args.server, *command], check=False).returncode:
            sys.exit(f"{args.task}: `{' '.join(command)[:60]}` failed in {args.server}")
    memory = name.replace("code-", "fix-", 1)
    mint = ["loom", "mint-token", "--subject", "issue-fix-long", "--org", ORG, "--roles", "writer"]
    minted = docker("exec", args.server, *mint, "--namespaces", memory, name, "--saves-to", memory)
    if minted.returncode:
        sys.exit(f"{args.task}: no token\n{minted.stderr[-1000:]}")
    file = Path(args.tokens) / f"{args.task}.txt"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.touch(mode=0o600)
    file.write_text(minted.stdout.strip().splitlines()[-1], encoding="utf-8")
    print(f"{args.task}: indexed at {base[:10]} in {name}; token in {file}")


def bug_report(task: dict[str, Any]) -> str:
    """The report's title, an empty line and its body, as the code host gives them now."""
    number = task["id"].rsplit("-", 1)[1]
    kind = f"pulls/{number[2:]}" if number.startswith("pr") else f"issues/{number}"
    url = f"https://api.github.com/repos/{task['repository']}/{kind}"
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=60) as answer:
        report = json.load(answer)
    return f"{report['title']}\n\n{report['body'] or ''}"


def prompt(task: dict[str, Any], report: str) -> str:
    return (
        "Fix this bug to solve the issue based on ../manual.yaml:\n"
        f"  instance_id: {task['id']}\n  repo: {task['repository']}\n"
        f"  base_commit: {task['base_commit']}\n  problem_statement: {report}"
    )


def prepare(name: str, task: dict[str, Any], image: str, network: str) -> None:
    """The container, the checkout at the base commit, the install, and the code hosts closed."""
    made = docker(
        *("create", "--name", name, "--cpus", "3", "--memory", "4g", "--pids-limit", "4096"),
        *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
        *(("--network", network) if network else ()),
        *(image, "sleep", "infinity"),
    )
    if made.returncode or docker("start", name).returncode:
        sys.exit(f"{name}: the container did not start\n{made.stderr}")
    docker("cp", str(HERE / "manual.yaml"), f"{name}:/work/manual.yaml")
    sh(
        name,
        f"git init -q testbed && cd testbed "
        f"&& git remote add origin https://github.com/{task['repository']}.git "
        f"&& git fetch -q --depth 1 origin {task['base_commit']} "
        f"&& git checkout -q --detach FETCH_HEAD && rm -f .git/FETCH_HEAD "
        f"&& pip install {INSTALL[task['repository']]} > ../setup.log 2>&1",
    )
    hosts = "".join(f"0.0.0.0 {host}\\n" for host in CODE_HOSTS.split())
    sh(name, f"printf '{hosts}' >> /etc/hosts", user="root")


def measures(stream: Path) -> tuple[float, int, bool]:
    """A session's dollars and model requests, and whether Loom's plugin and tools were loaded,
    from the agent's own stream."""
    dollars, requests, loom = 0.0, set(), False
    for line in stream.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a line the kill cut
        if row.get("type") == "assistant":
            requests.add(row.get("message", {}).get("id"))
        if row.get("type") == "result":
            dollars = float(row.get("total_cost_usd") or 0)
        if row.get("type") == "system" and row.get("subtype") == "init":
            served = [m for m in row.get("mcp_servers", []) if "loom" in str(m.get("name"))]
            loom = any(m.get("status") == "connected" for m in served) and any(
                "loom" in str(plugin.get("name")) for plugin in row.get("plugins", [])
            )
    return dollars, len(requests), loom


def session(args: argparse.Namespace) -> None:
    task, out = task_of(args.task), Path(args.out)
    arm = {"none": "N", "loom": "L"}[args.arm]
    name = f"issue-fix-long-{args.task}-{arm}-{args.repetition}".lower()
    cell = out / args.task / f"{arm}-{args.repetition}"
    cell.mkdir(parents=True, exist_ok=False)  # a session is never run over
    report = bug_report(task)
    (cell / "prompt.txt").write_text(prompt(task, report), encoding="utf-8")
    try:
        prepare(name, task, args.image, args.network)
        (cell / "setup.log").write_text(sh(name, "cat setup.log"), encoding="utf-8")
        if args.dry_run:
            print(f"{args.task}: checked out and installed; no agent ran")
            return
        key = Path(args.api_key_file).read_text().strip() if args.api_key_file else ""
        env = {**os.environ, **({"ANTHROPIC_API_KEY": key} if key else {})}
        command = [
            *("claude", "--print", "--output-format", "stream-json", "--verbose", "--model", MODEL),
            *("--include-hook-events", "--dangerously-skip-permissions"),
            *("--disallowedTools", "WebSearch,WebFetch"),
        ]
        handed = ["ANTHROPIC_API_KEY"]
        if arm == "L":
            docker("cp", str(args.plugin_dir), f"{name}:/work/plugin")
            command += ["--plugin-dir", "/work/plugin"]
            plugin_env = {
                "LOOM_BASE_URL": args.loom_url,
                "LOOM_API_KEY": Path(args.loom_token_file).read_text().strip(),
                "LOOM_CAPTURE_CONVERSATIONS": "false",
                "LOOM_WORKING_MEMORY": "off",
            }
            env |= plugin_env
            handed += (
                plugin_env  # these four only: no Loom setting of the caller's shell reaches it
            )
        started = time.monotonic()
        with (
            open(cell / "prompt.txt", "rb") as stdin,
            open(cell / "stream.jsonl", "wb") as stream,
        ):
            try:
                subprocess.run(
                    ["docker", "exec", "--interactive", *(x for k in handed for x in ("--env", k))]
                    + ["--workdir", "/work/testbed", name, *command],
                    stdin=stdin,
                    stdout=stream,
                    env=env,
                    timeout=WALL_CAP_S,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                print(f"{args.task}: stopped at the hour", file=sys.stderr)
        seconds = time.monotonic() - started
        patch = sh(name, "git add -A && git diff --cached", cwd="/work/testbed")
        (cell / "patch.diff").write_text(patch, encoding="utf-8")
    finally:
        docker("rm", "--force", "--volumes", name)
    dollars, requests, loom = measures(cell / "stream.jsonl")
    if not dollars:
        sys.exit(f"{args.task} {arm}: the agent's stream ends without its bill; no row")
    if loom != (arm == "L"):
        sys.exit(
            f"{args.task} {arm}: the stream shows Loom {'loaded' if loom else 'not loaded'}; no row"
        )
    rows = out / "sessions.tsv"
    new = not rows.exists()
    with open(rows, "a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        if new:
            writer.writerow(COLUMNS)
        row = (args.task, task["repository"], arm, args.repetition, f"{dollars:.6f}")
        writer.writerow((*row, f"{seconds:.1f}", requests, "no", ""))
    print(
        f"{args.task} {arm} {args.repetition}: ${dollars:.3f}, {seconds:.0f} s, {requests} requests"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("image", help="build the sandbox image")
    run = sub.add_parser("session", help="run one session and add its row")
    run.add_argument("--task", required=True)
    run.add_argument("--arm", choices=("none", "loom"), required=True)
    run.add_argument("--repetition", type=int, default=1)
    run.add_argument("--out", required=True)
    run.add_argument("--image", default=IMAGE)
    run.add_argument("--api-key-file", default="")
    run.add_argument("--network", default="", help="a Docker network for the container")
    run.add_argument("--loom-url", default="http://loom:7777", help="as the container reaches it")
    run.add_argument("--loom-token-file", default="")
    run.add_argument("--plugin-dir", default=HERE.parents[1] / "integrations/claude-code-plugin")
    run.add_argument("--dry-run", action="store_true")
    sub.add_parser("settings", help="print the lines a Loom stack's .env needs for the 23 tasks")
    ix = sub.add_parser("index", help="index one task's repository at its base commit")
    ix.add_argument("--task", required=True)
    ix.add_argument("--server", default="loom-server", help="the Loom server's container")
    ix.add_argument("--tokens", default="tokens", help="the directory the task's token goes to")
    args = ap.parse_args()
    if args.action == "image":
        sys.exit(
            subprocess.run(["docker", "build", "-t", IMAGE, str(HERE)], check=False).returncode
        )
    if args.action == "settings":
        return print(settings())
    if args.action == "index":
        return index(args)
    if args.arm == "loom" and not args.dry_run and not args.loom_token_file:
        ap.error("--arm loom needs --loom-token-file")
    session(args)


if __name__ == "__main__":
    main()
