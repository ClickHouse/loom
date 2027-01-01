"""Freeze paired issue-fix assignments and construct one native client per checkout."""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StrictBool, model_validator

from bench.code_cost import ARMS, MCP_PREFIX, Row
from bench.sdk_issue_resolution import digest, git, read_grader, read_task

PLUGINS = Path(__file__).resolve().parents[1] / "integrations"
CODE = "/mcp?toolset=coding&schema_profile=plugin&mode=code"
HOME = "/client"


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Location(Frozen):
    path: str
    line: PositiveInt


class Task(Frozen):
    issue: Path
    checkout: Path
    grader: Path
    revision: str = Field(pattern="^[0-9a-f]{40}$")
    origin: str
    location: Location | None = None
    long: StrictBool
    multi_file: StrictBool
    known_site: StrictBool
    namespace: str = Field(min_length=1)
    server: str
    candidate: str | None = None

    @model_validator(mode="after")
    def endpoints(self) -> Self:
        for value in (self.origin, self.server, self.candidate):
            if value is None:
                continue
            url = urlsplit(value)
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username is not None
                or url.query
                or url.fragment
                or value.endswith("/")
            ):
                raise ValueError("expected a base URL without credentials, query or trailing slash")
        return self


Method = Literal["off", "support", "pagerank", "weighted"]


class Ranking(Frozen):
    connectivity: Method = "off"

    @property
    def selected(self) -> bool:
        return self.connectivity != "off"


def check_ranking(assignment: Row, receipt: Row) -> None:
    field = "candidate_search"
    if field not in assignment and field not in receipt:
        return
    if assignment.get("arm") != "F" or field not in assignment or field not in receipt:
        raise ValueError("unexpected or missing candidate search policy")
    expected = Ranking.model_validate(assignment[field], strict=True)
    if not expected.selected or Ranking.model_validate(receipt[field], strict=True) != expected:
        raise ValueError("candidate search policy differs from assignment")


class Profile(Frozen):
    version: str = Field(min_length=1)
    home: Path
    tool_prefix: str = Field(default="", pattern=rf"^$|^{MCP_PREFIX}$")
    read_only: StrictBool = False
    compact: StrictBool = False
    ranking: Ranking = Field(default_factory=Ranking)
    recall_holdout: StrictBool = False


class Study(Frozen):
    run: str = Field(min_length=1)
    image: str = Field(pattern=r"^[A-Za-z0-9._/:-]+@sha256:[a-f0-9]{64}$")
    network: str = Field(pattern="^[A-Za-z0-9_.-]+$")
    format: Literal["stream-json", "exec-json"]
    model: str = Field(min_length=1)
    effort: str = Field(pattern="^[a-z_]+$")
    cache_policy: str = Field(min_length=1)
    timeout_s: PositiveInt
    attempt_cents: PositiveInt
    seed: int
    repetitions: PositiveInt
    arms: list[str] = Field(min_length=2)
    code_version: str = Field(min_length=1)
    pointer_trust: Path | None = None
    profiles: dict[str, Profile]
    tasks: list[Task] = Field(min_length=1)

    @model_validator(mode="after")
    def treatments(self) -> Self:
        arms = set(self.arms)
        if arms - ARMS.keys() or len(arms) != len(self.arms):
            raise ValueError("select distinct arms from A through F")
        if (self.exec_json and "C" in arms) != (self.pointer_trust is not None):
            raise ValueError("exec-json arm C needs reviewed hook trust settings")
        if self.network in ("host", "bridge", "default"):
            raise ValueError("use a dedicated network")
        if self.profiles.keys() != arms.intersection("DEF"):
            raise ValueError("supply native profiles for the selected D, E and F arms")
        for arm, profile in self.profiles.items():
            if arm in "EF" and not profile.tool_prefix:
                raise ValueError("a comparison needs an observed tool prefix")
            if arm == "E" and not profile.read_only:
                raise ValueError("the comparator needs a read-only grant")
            if profile.ranking.selected and not profile.compact:
                raise ValueError("ranking needs the compact candidate")
            if profile.compact and arm != "F":
                raise ValueError("compact is a candidate treatment")
            if profile.recall_holdout and arm != "D":
                raise ValueError("the recall toggle applies to the full plugin")
            required = (
                ".codex/config.toml" if self.exec_json else "plugin/.claude-plugin/plugin.json"
            )
            if not (profile.home / required).is_file() and not (
                arm == "E" and not self.exec_json and (profile.home / "mcp.json").is_file()
            ):
                raise ValueError(f"missing native profile for {arm}")
        return self

    @property
    def exec_json(self) -> bool:
        return self.format == "exec-json"

    @property
    def plugin(self) -> Path:
        return PLUGINS / ("codex-plugin" if self.exec_json else "claude-code-plugin")


def fingerprint(root: Path) -> str:
    """Bind approval to the reviewed files. A profile must be self-contained."""
    files = {}
    for entry in sorted(root.rglob("*")):
        if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
            raise ValueError("a client profile must contain only directories and ordinary files")
        if entry.is_file():
            files[str(entry.relative_to(root))] = hashlib.sha256(entry.read_bytes()).hexdigest()
    return digest(files)


def freeze(study: Study) -> tuple[Row, dict[str, Row]]:
    tasks = {}
    for task in study.tasks:
        issue = read_task(task.issue, task.revision)
        name = issue["instance_id"]
        if name in tasks or not re.fullmatch("[A-Za-z0-9_.-]+", name):
            raise ValueError("use a unique, opaque task id")
        git(task.checkout, "cat-file", "-e", f"{task.revision}^{{commit}}")
        grader = read_grader(task.grader)
        if not 0 < grader["timeout_s"] < float("inf"):
            raise ValueError("invalid grader timeout")
        if len(set(grader["selected_tests"])) < 2:
            raise ValueError("select both the repair and regression tests")
        for argument in grader["command"]:
            argument.format(patch="patch", output="output")
        tasks[name] = {"issue": issue, "grader": grader, "task": task}
    homes = {arm: fingerprint(p.home) for arm, p in study.profiles.items()}
    if "C" in study.arms:
        homes["C"] = fingerprint(study.plugin)
    if study.pointer_trust:
        homes["trust"] = digest(study.pointer_trust.read_text())
    inputs = {name: [digest(r["issue"]), digest(r["grader"])] for name, r in tasks.items()}
    protocol = digest([study.model_dump(mode="json"), homes, inputs])
    rng = random.Random(study.seed)
    order = study.arms.copy()
    rng.shuffle(order)
    cells = []
    for repeat in range(1, study.repetitions + 1):
        names = list(tasks)
        rng.shuffle(names)
        for name in names:
            for arm in order:
                attempt = digest([protocol, name, repeat, arm])
                cell: Row = {"task": name, "arm": arm, "repetition": repeat, "attempt": attempt}
                if arm == "F" and study.profiles[arm].ranking.selected:
                    cell["candidate_search"] = study.profiles[arm].ranking.model_dump()
                cells.append(cell)
            order = order[1:] + order[:1]
    return {
        "protocol": protocol,
        "reserved_cents": study.attempt_cents * len(cells),
        "cells": cells,
        "profiles": homes,
    }, tasks


def credentials(index: int, arm: str, *, exec_json: bool) -> dict[str, str]:
    """One provider allowance and, when present, one task-scoped server grant."""
    prefix = f"BENCH_{index}_"
    key = "CODEX_API_KEY" if exec_json else "ANTHROPIC_API_KEY"
    env = {key: os.environ.get(prefix + "MODEL", "")}
    if arm != "A":
        env["COMPARATOR_TOKEN" if arm == "E" else "LOOM_API_KEY"] = os.environ.get(
            prefix + "SERVER", ""
        )
    if any(not value.strip() for value in env.values()):
        raise ValueError(f"missing credentials for assignment {index}")
    return env


def code_tools(home: Path, task: Task, *, pointers: bool, exec_json: bool, trust: str) -> None:
    url = task.server + CODE
    hook = f"node {HOME}/pointer/hooks/loom-prompt-pack.mjs UserPromptSubmit"
    if exec_json:
        folder = home / ".codex"
        folder.mkdir()
        (folder / "config.toml").write_text(
            f"{trust}\n[mcp_servers.loom]\nurl = {json.dumps(url)}\n"
            'bearer_token_env_var = "LOOM_API_KEY"\n'
            'http_headers = { "X-Loom-Tool-Loading" = "on-demand" }\n'
        )
        settings = folder / "hooks.json"
        hook += " codex"
    else:
        config = {
            "type": "http",
            "url": url,
            "headers": {
                "Authorization": "Bearer ${LOOM_API_KEY}",
                "X-Loom-Tool-Loading": "on-demand",
            },
        }
        (home / "mcp.json").write_text(json.dumps({"mcpServers": {"loom": config}}))
        settings = home / "settings.json"
    if pointers:
        command = {"type": "command", "command": hook}
        settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [command]}]}}))


def native(
    study: Study, task: Task, arm: str, home: Path, env: dict[str, str], plan: Row
) -> list[str]:
    """Only the assigned setup is visible in the disposable client home."""
    profile = study.profiles.get(arm)
    if profile:
        shutil.copytree(profile.home, home, symlinks=True)
        if fingerprint(home) != plan["profiles"][arm]:
            raise ValueError("client profile changed after approval")
        if profile.compact:
            env["LOOM_PROMPT_PLAN"] = "compact"
            if profile.ranking.connectivity != "off":
                env["LOOM_PROMPT_CONNECTIVITY"] = profile.ranking.connectivity
        if profile.recall_holdout:
            env["LOOM_RECALL_HOLDOUT"] = "100"
    else:
        home.mkdir()
    if arm in "BCDF":
        server = (task.candidate if arm == "F" else None) or task.server
        env["LOOM_BASE_URL"] = server
    if arm in "BC":
        trust = study.pointer_trust.read_text() if study.pointer_trust else ""
        if study.pointer_trust and digest(trust) != plan["profiles"]["trust"]:
            raise ValueError("hook trust changed after approval")
        code_tools(home, task, pointers=arm == "C", exec_json=study.exec_json, trust=trust)
        if arm == "C":
            shutil.copytree(study.plugin, home / "pointer", symlinks=True)
            if fingerprint(home / "pointer") != plan["profiles"]["C"]:
                raise ValueError("pointer code changed after approval")
    if study.exec_json:
        (home / ".codex").mkdir(exist_ok=True)
        env["CODEX_HOME"] = HOME + "/.codex"
        return [
            "codex",
            "exec",
            "--json",
            "--sandbox",
            "workspace-write",
            "--model",
            study.model,
            "-c",
            f'model_reasoning_effort="{study.effort}"',
            "-c",
            "features.multi_agent=false",
            "-c",
            'web_search="disabled"',
            "-",
        ]
    command = [
        "claude",
        "--print",
        "--verbose",
        "--output-format",
        "stream-json",
        "--include-hook-events",
        "--no-session-persistence",
        "--setting-sources",
        "user",
        "--model",
        study.model,
        "--effort",
        study.effort,
        "--max-budget-usd",
        f"{study.attempt_cents / 100:.2f}",
        "--allowedTools",
        "Read,Glob,Grep,Edit,Write,Bash,mcp__*",
        "--disallowedTools",
        "Agent,Task,WebFetch,WebSearch",
    ]
    if arm in "ABC" or (home / "mcp.json").exists():
        command += ["--strict-mcp-config"]
    if (home / "mcp.json").exists():
        command += ["--mcp-config", HOME + "/mcp.json"]
    if (home / "plugin").exists():
        command += ["--plugin-dir", HOME + "/plugin"]
    if (home / "settings.json").exists():
        command += ["--settings", HOME + "/settings.json"]
    return command
