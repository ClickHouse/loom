"""Plan, launch and grade paired issue fixes. Only run starts clients and spends money."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import BinaryIO

import httpx

from bench._http import post_json
from bench.agent_traj.claude_code_driver import run_process_group
from bench.client_receipts import MixedSessions, Session
from bench.client_spans import Spans
from bench.code_clients import HOME, Location, Study, Task, credentials, freeze, native
from bench.code_cost import Row
from bench.sdk_issue_resolution import digest, git, grade_outcome, write_json


class Observed(Spans):
    """Time the first verified source window that contains the frozen oracle line."""

    def __init__(self, root: Path, controls: Row, location: Location | None):
        super().__init__(root, controls)
        self.location = location
        self.first: float | None = None
        self.started = time.monotonic()

    def _record(
        self, path: str, start: int, end: int, text: str, *, local: bool, stripped: bool = False
    ) -> None:
        super()._record(path, start, end, text, local=local, stripped=stripped)
        if self.first is None and self.location and start <= self.location.line <= end:
            if (self.root / path).relative_to(self.root).as_posix() == self.location.path:
                self.first = time.monotonic() - self.started


def checkout(task: Task, root: Path) -> None:
    """A shallow fetch leaves no alternate, working tree files or remote for the source store."""
    root.mkdir()
    git(root, "init", "-q")
    git(
        root,
        "fetch",
        "-q",
        "--depth=1",
        "--no-tags",
        task.checkout.resolve().as_uri(),
        task.revision,
    )
    git(root, "checkout", "-q", "--detach", task.revision)
    (root / ".git/FETCH_HEAD").unlink()
    git(root, "remote", "add", "origin", task.origin)


def container(study: Study, root: Path, env: dict[str, str], command: list[str]) -> list[str]:
    # Mount the checkout at the same path so absolute Read paths match the live collector.
    return [
        "docker",
        "run",
        "--interactive",
        "--rm",
        "--pull=never",
        "--cidfile",
        str(root.parent / "cid"),
        "--network",
        study.network,
        "--read-only",
        "--tmpfs",
        "/tmp",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--volume",
        f"{root}:{root}",
        "--volume",
        f"{root}/.git:{root}/.git:ro",
        "--volume",
        f"{root.parent / 'home'}:{HOME}",
        "--workdir",
        str(root),
        "--env",
        f"HOME={HOME}",
        *(arg for key in env for arg in ("--env", key)),
        "--entrypoint",
        command[0],
        study.image,
        *command[1:],
    ]


def cleanup(cidfile: Path) -> None:
    # A timeout kills the local CLI. Remove its container before grading or starting another.
    if not cidfile.exists():
        return
    cid = cidfile.read_text().strip()
    if not re.fullmatch("[a-f0-9]{64}", cid):
        raise RuntimeError("cannot verify container identity")
    result = subprocess.run(
        ["docker", "rm", "--force", "--volumes", cid], capture_output=True, timeout=30
    )
    if result.returncode and b"No such container" not in result.stderr:
        raise RuntimeError("container cleanup failed")


def consume(session: Session, stream: BinaryIO) -> None:
    with stream:
        session.consume(stream)


def launch(
    study: Study,
    root: Path,
    command: list[str],
    env: dict[str, str],
    session: Session,
    prompt: str,
    row: Row,
) -> None:
    reader, writer = os.pipe()
    with ThreadPoolExecutor(max_workers=1) as pool:
        collected = pool.submit(consume, session, os.fdopen(reader, "rb"))
        try:
            with os.fdopen(writer, "wb") as stdout, tempfile.TemporaryFile() as stdin:
                stdin.write(prompt.encode())
                stdin.seek(0)
                code, timeout = run_process_group(
                    container(study, root, env, command),
                    cwd=root.parent,
                    env=os.environ | env,
                    stdin=stdin,
                    stdout=stdout,
                    stderr=subprocess.DEVNULL,
                    timeout_s=study.timeout_s,
                    grace_s=1,
                )
                row["exit_code"] = code
                row["state"] = "timeout" if timeout else "client_error" if code else "finished"
        finally:
            cleanup(root.parent / "cid")
        collected.result()


def grade(grader: Row, root: Path, cell: Path) -> Row:
    """Offer the same patch and neutral paths to the external test oracle in every arm."""
    git(root, "add", "-A")
    patch = git(root, "diff", "--cached", "--binary", "--no-renames", "HEAD")
    (cell / "agent.diff").write_bytes(patch)
    output = cell / "grade.json"
    command = [
        arg.format(patch=str(cell / "agent.diff"), output=str(output)) for arg in grader["command"]
    ]
    status, timeout = run_process_group(
        command,
        cwd=cell,
        env={"PATH": os.environ["PATH"]},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout_s=grader["timeout_s"],
    )
    try:
        report = json.loads(output.read_bytes())
    except (FileNotFoundError, ValueError):
        report = None
    outcome = grade_outcome(report, grader["selected_tests"], status, timeout)
    return {
        "grader_exit_code": status,
        "grader_timed_out": timeout,
        "grader_status": outcome["status"],
        "resolved": outcome["resolved"],
    }


def initial(study: Study, plan: Row, info: Row, assignment: Row) -> Row:
    task: Task = info["task"]
    arm = assignment["arm"]
    profile = study.profiles.get(arm)
    return {
        **assignment,
        "protocol": plan["protocol"],
        "repository": digest(info["issue"]["repo"]),
        "model": study.model,
        "client": study.format + "-" + digest(study.image),
        "version": profile.version if profile else study.code_version if arm != "A" else None,
        "tool_prefix": profile.tool_prefix if profile else None,
        "cache_policy": study.cache_policy,
        "instructions": digest(info["issue"]["problem_statement"]),
        "oracle": digest(info["grader"]),
        "revision": task.revision,
        "long": task.long,
        "known_site": task.known_site,
        "multi_file": task.multi_file,
        "state": "setup_error",
        "resolved": None,
        "stream_complete": False,
        "tool_calls": {},
        "dollars": None,
        "server_dollars": 0 if arm == "A" else None,
    }


def attempt(
    study: Study, plan: Row, info: Row, row: Row, env: dict[str, str], cell: Path, scratch: Path
) -> None:
    task: Task = info["task"]
    issue = info["issue"]
    root = scratch / "checkout"
    checkout(task, root)
    if row["arm"] in "BCDF":
        env["LOOM_CODE_REPO"] = issue["repo"]
    command = native(study, task, row["arm"], scratch / "home", env, plan)
    spans = Observed(
        root, {**row, "namespace": task.namespace, "repo": issue["repo"]}, task.location
    )
    session = Session(spans, codex=study.exec_json, include_hooks=True)
    row["state"] = "interrupted"
    try:
        launch(study, root, command, env, session, issue["problem_statement"], row)
    except MixedSessions:
        # Neither session's result can stand for the whole attempt.
        row["state"] = "mixed_stream"
        session.terminal = None
        session.invalid = True
    finally:
        row.update(session.receipt(row))
        row["first_correct_seconds"] = spans.first
        row["client_seconds"] = row["wall_seconds"]
        row["wall_seconds"] = time.monotonic() - spans.started
    if row["state"] == "finished":
        if (session.terminal or {}).get("is_error"):
            row["state"] = "client_error"
        elif not row["stream_complete"]:
            row["state"] = "incomplete"
    if row.get("exit_code") not in (125, 126, 127):
        row.update(grade(info["grader"], root, cell))
        row["elapsed_seconds"] = time.monotonic() - spans.started


def preflight(assignment: Row, info: Row, env: dict[str, str]) -> None:
    if assignment["arm"] not in "BCDF":
        return
    task: Task = info["task"]
    url = (task.candidate if assignment["arm"] == "F" else None) or task.server
    try:
        with httpx.Client(trust_env=False) as client:
            status = post_json(
                client,
                url + "/v1/code.index_status",
                {"namespace": task.namespace, "brief": True, "commit": task.revision},
                token=env["LOOM_API_KEY"],
                timeout_s=10,
                waits_429=0,
            )
    except (httpx.HTTPError, ValueError):
        raise ValueError("cannot verify the task index") from None
    coverage = status.get("commit_coverage") if isinstance(status, dict) else None
    if (
        not isinstance(status, dict)
        or not isinstance(coverage, dict)
        or coverage.get("commit") != task.revision
        or coverage.get("ready") is not True
        or status.get("namespace") != task.namespace
        or status.get("repo") != info["issue"]["repo"]
        or status.get("git_head") != task.revision
    ):
        raise ValueError("the task index differs from the checkout")


def run(study: Study, out: Path, approved: str, cap: Decimal) -> None:
    plan, tasks = freeze(study)
    if approved != plan["protocol"]:
        raise ValueError("plan differs from approval")
    if not cap.is_finite() or cap * 100 < plan["reserved_cents"]:
        raise ValueError("allowance does not cover every assignment")
    grants = [
        credentials(i, cell["arm"], exec_json=study.exec_json)
        for i, cell in enumerate(plan["cells"], start=1)
    ]
    if out.exists():
        raise FileExistsError("choose a fresh output directory")
    for assignment, env in zip(plan["cells"], grants, strict=True):
        preflight(assignment, tasks[assignment["task"]], env)
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    write_json(out / "plan.json", plan)
    with (out / "receipts.jsonl").open("x") as receipts:
        for assignment, env in zip(plan["cells"], grants, strict=True):
            info = tasks[assignment["task"]]
            cell = out / assignment["attempt"]
            cell.mkdir(mode=0o700)
            row = initial(study, plan, info, assignment)
            write_json(cell / "started.json", row)
            try:
                with tempfile.TemporaryDirectory() as directory:
                    attempt(study, plan, info, row, env, cell, Path(directory).resolve())
                    if assignment["arm"] in "BCDF":
                        row["index_verified"] = False
                        preflight(assignment, info, env)
                        row["index_verified"] = True
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                row["error"] = type(exc).__name__
            finally:
                receipts.write(json.dumps(row, allow_nan=False) + "\n")
                receipts.flush()
                os.fsync(receipts.fileno())
            if (
                row.get("error")
                or row.get("exit_code") in (125, 126, 127)
                or row.get("grader_status") == "invalid_setup"
            ):
                raise RuntimeError(f"assignment {cell.name} failed, inspect the receipts")
            if (
                row["dollars"] is not None
                and Decimal(str(row["dollars"])) * 100 > study.attempt_cents
            ):
                raise RuntimeError("client exceeded its reservation, check provider quotas")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("plan").add_argument("study", type=Path)
    live = sub.add_parser("run")
    live.add_argument("study", type=Path)
    live.add_argument("out", type=Path)
    live.add_argument("--approved-plan", required=True)
    live.add_argument("--max-usd", type=Decimal, required=True)
    args = parser.parse_args()
    study = Study.model_validate_json(args.study.read_bytes())
    if args.action == "plan":
        print(json.dumps(freeze(study)[0], indent=2))
    else:
        run(study, args.out.resolve(), args.approved_plan, args.max_usd)


if __name__ == "__main__":
    main()
