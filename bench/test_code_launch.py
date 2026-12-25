"""Exercise the actual launcher, event pipe and external grader without a daemon or model."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from bench import code_billing as billing
from bench import code_launch as live
from bench.code_clients import Study, freeze, native
from bench.code_cost import Row, report
from bench.sdk_issue_resolution import git, write_json

# The fake runtime passes only the requested variables, then execs the synthetic native CLI.
RUNTIME = """
import os, sys
from pathlib import Path
args = sys.argv
assert args[1] == "run"
assert "--cap-drop=ALL" in args and "--read-only" in args and "--pull=never" in args
home = next(a.split(":")[0] for a in args if a.endswith(":/client"))
assert "private-" not in str(args) and "private prompt" not in str(args)
env = {}
for opt,key in zip(args,args[1:]):
    if opt == "--env":
        name, _, value = key.partition("=")
        env[name] = value or os.environ[name]
assert env["HOME"] == "/client"
env["HOME"] = home
os.chdir(args[args.index("--workdir")+1])
index = args.index("--entrypoint")+1
binary = str(Path(__file__).with_name(args[index]))
os.execve(binary, [binary, *args[index+2:]], env)
"""

CLIENT = r"""
import json, os, sys, time
from pathlib import Path
def event(**e):
    print(json.dumps(e), flush=True)

home = Path(os.environ["HOME"])
assert "CROSS_ARM" not in os.environ
assert sys.stdin.read() == "private prompt"
assert Path("value.py").read_text() == "wrong\n"
assert not Path("untracked").exists() and not (home/"seen").exists()
assert not Path(".git/FETCH_HEAD").exists()
(home/"seen").touch()
args = sys.argv
model = args[args.index("--model")+1]
if args[1] == "exec":
    assert os.environ["CODEX_HOME"] == "/client/.codex" and (home/".codex").is_dir()
    assert "--json" in args and args[-1] == "-" and "CODEX_API_KEY" in os.environ
    if "LOOM_API_KEY" in os.environ:
        config = (home/".codex/config.toml").read_text()
        assert "mode=code" in config and "LOOM_API_KEY" in config
    event(type="thread.started",thread_id="id")
    event(type="turn.started")
    event(type="turn.completed",usage={"input_tokens":29,"cached_input_tokens":9,
        "output_tokens":3,"reasoning_output_tokens":2})
    sys.exit(0)
assert "--include-hook-events" in args and "--print" in args and "ANTHROPIC_API_KEY" in os.environ
plugins = []
tools = ["Read"]
if (home/"plugin").exists():
    assert "--plugin-dir" in args
    plugins = [{"name":"clickhouse-loom"}]
    tools += ["mcp__plugin_clickhouse-loom_loom__loom_code_read"]
    if (home/"candidate").exists():
        assert os.environ["LOOM_PROMPT_PLAN"] == "compact"
    else:
        assert "LOOM_PROMPT_PLAN" not in os.environ
elif "COMPARATOR_TOKEN" in os.environ:
    assert "--mcp-config" in args and "LOOM_API_KEY" not in os.environ
    tools += ["mcp__other__read"]
elif "LOOM_API_KEY" in os.environ:
    assert "--strict-mcp-config" in args and "--mcp-config" in args
    config = (home/"mcp.json").read_text()
    assert "mode=code" in config and "private" not in config
    tools += ["mcp__loom__loom_code_read"]
else:
    assert "--strict-mcp-config" in args and "--mcp-config" not in args
    assert "LOOM_BASE_URL" not in os.environ
event(type="system",subtype="init",session_id="private",tools=tools,plugins=plugins,
    cwd=os.getcwd())
if (home/"pointer").exists():
    assert "--settings" in args
    assert "loom-prompt-pack.mjs" in (home/"settings.json").read_text()
    context = "Loom index pointers for this prompt, in the index\n- value.py:1"
    event(type="system",subtype="hook_response",hook_event="UserPromptSubmit",exit_code=0,
        stdout=json.dumps({"hookSpecificOutput":{"additionalContext":context}}))
event(type="assistant",message={"id":"id","content":[{"type":"tool_use","name":"Read",
      "id":"t","input":{"file_path":"value.py"}}]})
event(type="user",message={"content":[{"type":"tool_result","tool_use_id":"t",
      "content":"1→wrong\n"}]})
if model=="timeout" and len(tools)==1:
    print('{"type":', end="", flush=True)
    time.sleep(30)
event(type="result",total_cost_usd=0.2,usage={"input_tokens":2,"output_tokens":3})
if model=="mixed":
    event(type="result",total_cost_usd=0.3)
if len(tools)==1:
    sys.exit(1)
Path("value.py").write_text("right\n")
"""

GRADE = """
import json, os, sys
from pathlib import Path
assert "BENCH_1_MODEL" not in os.environ
ok = "+right" in Path(sys.argv[1]).read_text()
Path(sys.argv[2]).write_text(json.dumps({
    "valid":True,"resolved":ok,"missing_tests":[],
    "selected_test_statuses":{"repair":"PASSED" if ok else "FAILED","regression":"PASSED"}}))
"""


@pytest.fixture()
def spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Row:
    for name, source in (("docker", RUNTIME), ("claude", CLIENT), ("codex", CLIENT)):
        binary = tmp_path / name
        binary.write_text(f"#!{sys.executable}\n" + source)
        binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CROSS_ARM", "private")
    for index in range(1, 7):
        for name in ("MODEL", "SERVER"):
            monkeypatch.setenv(f"BENCH_{index}_{name}", f"private-{index}-{name}")
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "value.py").write_text("wrong\n")
    git(repo, "add", ".")
    who = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
    revision = git(
        repo, *who, "commit-tree", git(repo, "write-tree").decode().strip(), "-m", "base"
    )
    sha = revision.decode().strip()
    git(repo, "update-ref", "HEAD", sha)

    class Status(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            assert self.path == "/v1/code.index_status"
            assert self.headers["Authorization"].startswith("Bearer private-")
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request["brief"] is True and request["commit"] == sha
            coverage = dict(commit=sha, fast=True, ready=True)
            payload = json.dumps(
                dict(namespace="cart", repo="team/cart", git_head=sha, commit_coverage=coverage)
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = HTTPServer(("127.0.0.1", 0), Status)
    worker = threading.Thread(target=server.serve_forever, args=(0.05,))
    worker.start()
    request.addfinalizer(worker.join)
    request.addfinalizer(server.server_close)
    request.addfinalizer(server.shutdown)
    (repo / "untracked").touch()
    (repo / "value.py").write_text("unpublished")
    write_json(
        tmp_path / "issue.json",
        dict(
            instance_id="cart",
            repo="team/cart",
            base_commit=sha,
            problem_statement="private prompt",
        ),
    )
    (tmp_path / "grader.py").write_text(GRADE)
    write_json(
        tmp_path / "grader.json",
        dict(
            command=[sys.executable, str(tmp_path / "grader.py"), "{patch}", "{output}"],
            timeout_s=5,
            selected_tests=["repair", "regression"],
        ),
    )
    return {
        "run": "trial",
        "image": "client@sha256:" + "a" * 64,
        "network": "trial",
        "format": "stream-json",
        "model": "fake",
        "effort": "high",
        "cache_policy": "isolated",
        "timeout_s": 5,
        "attempt_cents": 45,
        "seed": 128,
        "repetitions": 1,
        "arms": ["A", "B"],
        "code_version": "1",
        "profiles": {},
        "tasks": [
            dict(
                issue=str(tmp_path / "issue.json"),
                checkout=str(repo),
                grader=str(tmp_path / "grader.json"),
                revision=sha,
                origin="https://example.invalid/team/cart.git",
                long=False,
                multi_file=True,
                known_site=True,
                namespace="cart",
                location=dict(path="value.py", line=1),
                server=f"http://127.0.0.1:{server.server_port}",
            )
        ],
    }


def run_cli(tmp_path: Path, spec: Row) -> list[Row]:
    write_json(tmp_path / "study.json", spec)
    cli = [sys.executable, "-m", "bench.code_launch"]
    path, out = str(tmp_path / "study.json"), tmp_path / "run"
    plan = json.loads(subprocess.check_output([*cli, "plan", path]))
    subprocess.run(
        [*cli, "run", path, str(out), "--approved-plan", plan["protocol"], "--max-usd", "3"],
        check=True,
    )
    raw = (out / "receipts.jsonl").read_text()
    assert "private" not in raw and "value.py" not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    assert [r["attempt"] for r in rows] == [r["attempt"] for r in plan["cells"]]
    return rows


def test_all_arms(tmp_path: Path, spec: Row) -> None:
    spec["arms"] = list("ABCDEF")
    for arm in "DF":
        profile = tmp_path / arm
        plugin = profile / "plugin/.claude-plugin"
        plugin.mkdir(parents=True)
        (plugin / "plugin.json").write_text("{}")
        spec["profiles"][arm] = dict(home=str(profile), version="1")
    (tmp_path / "F/candidate").touch()
    spec["profiles"]["F"].update(compact=True, tool_prefix="mcp__plugin_clickhouse-loom_loom__")
    (tmp_path / "E").mkdir()
    (tmp_path / "E/mcp.json").write_text("{}")
    spec["profiles"]["E"] = dict(
        home=str(tmp_path / "E"), version="1", read_only=True, tool_prefix="mcp__other__"
    )
    rows = run_cli(tmp_path, spec)
    by_arm = {r["arm"]: r for r in rows}
    assert all(r["stream_complete"] for r in rows), rows
    # Only A leaves the read file alone. A subsequent edit can race its local proof.
    assert by_arm["A"]["first_correct_seconds"] is not None, by_arm["A"]
    assert by_arm["A"]["resolved"] is False and by_arm["A"]["dollars"] == 0.2
    assert by_arm["A"]["state"] == "client_error" and by_arm["C"]["pointers_delivered"] == 1
    assert all(by_arm[arm]["resolved"] for arm in "BCDEF")
    for left, right in ("AB", "BC", "CD", "AE", "AF", "DF", "EF"):
        assert report(rows, left, right)["treatment"]["verified"]


def test_exec_json(tmp_path: Path, spec: Row) -> None:
    rows = run_cli(tmp_path, dict(spec, format="exec-json"))
    for row in rows:
        assert row["input_tokens"] == 20 and row["output_tokens"] == 3
        assert row["stream_complete"] and row["listed"] is None and row["dollars"] is None
        assert row["resolved"] is False and row["grader_status"] == "graded"
    assert not report(rows, "A", "B")["treatment"]["verified"]


def test_failed_grader_stops_after_receipt(tmp_path: Path, spec: Row) -> None:
    (tmp_path / "grader.py").write_text("raise SystemExit(2)\n")
    study = Study.model_validate(dict(spec, arms=["B", "C"]))
    plan, _ = freeze(study)
    out = tmp_path / "run"
    with pytest.raises(RuntimeError, match="failed"):
        live.run(study, out, plan["protocol"], Decimal("1"))
    (row,) = billing.attempts(out)
    assert row["attempt"] == plan["cells"][0]["attempt"]
    assert row["dollars"] == 0.2 and row["resolved"] is None
    assert row["grader_status"] == "invalid_setup" and row["grader_exit_code"] == 2
    assert not (out / plan["cells"][1]["attempt"]).exists()


def test_timeout_and_cutoff(tmp_path: Path, spec: Row) -> None:
    rows = run_cli(tmp_path, dict(spec, model="timeout", timeout_s=1))
    cut = next(r for r in rows if r["arm"] == "A")
    assert cut["state"] == "timeout" and cut["resolved"] is False
    assert cut["dollars"] is None and cut["stream_complete"] is False
    assert cut["tool_calls"] == {"Read": 1}
    assert report(rows, "A", "B")["groups"]["all"]["priced"] == 0


def test_mixed_sessions(tmp_path: Path, spec: Row) -> None:
    rows = run_cli(tmp_path, dict(spec, model="mixed"))
    assert all(r["state"] == "mixed_stream" and r["dollars"] is None for r in rows)


def test_plan_approval_and_caps(tmp_path: Path, spec: Row, monkeypatch: pytest.MonkeyPatch) -> None:
    study = Study.model_validate(dict(spec, repetitions=2))
    plan, _ = freeze(study)
    arms = [c["arm"] for c in plan["cells"]]
    assert arms[:2] == arms[3:1:-1]
    out = tmp_path / "no-run"
    with pytest.raises(ValueError, match="allowance"):
        live.run(study, out, plan["protocol"], Decimal("1.79"))
    monkeypatch.delenv("BENCH_4_MODEL")
    with pytest.raises(ValueError, match="assignment 4"):
        live.run(study, out, plan["protocol"], Decimal("1.80"))
    study.tasks[0].issue.write_text(study.tasks[0].issue.read_text().replace("private", "changed"))
    with pytest.raises(ValueError, match="approval"):
        live.run(study, out, plan["protocol"], Decimal("1.80"))
    assert not out.exists()


def test_invoices_keep_cut_charges_and_no_double_count() -> None:
    charge = {
        "model": "model",
        "tier": "standard",
        "epoch": "trial",
        "unit": 100,
        "tokens": dict(
            input_tokens=25,
            cache_creation_input_tokens=5,
            cache_read_input_tokens=10,
            output_tokens=10,
        ),
        "rates": dict(
            input_tokens=1,
            cache_creation_input_tokens=2,
            cache_read_input_tokens="0.1",
            output_tokens=3,
        ),
        "input_includes_reads": True,
        "input_includes_writes": True,
        "request": "opaque",
        "extra_usd": "0.05",
    }
    rows: list[Row] = [
        {"attempt": "1", "arm": "B", "dollars": 0.51, "resolved": True},
        {"attempt": "2", "arm": "B", "dollars": None, "resolved": False},
        {"attempt": "3", "arm": "C", "dollars": 0.5, "resolved": False},
        {"attempt": "4", "arm": "C", "dollars": 0.9, "resolved": None},
    ]
    server = {"complete": True, "billed_usd": 0.1}
    included = billing.Statement.model_validate(
        dict(
            attempt="1",
            client=dict(complete=True, billed_usd=0.57, requests=[charge]),
            includes_children=True,
            server=server,
        )
    )
    separate = billing.Statement.model_validate(
        dict(
            attempt="2",
            client=dict(complete=True, billed_usd=0.5),
            includes_children=False,
            children=dict(complete=True, billed_usd=0.3),
            server=server,
        )
    )
    cut = billing.Statement.model_validate(
        dict(attempt="3", client=dict(complete=False, billed_usd=0.4), includes_children=True)
    )
    parent, child, partial, missing = billing.join(rows, [included, separate, cut])
    assert parent["task_dollars"] == 0.67
    assert parent["client_difference_usd"] == 0.06
    assert parent["billing"]["client"]["calculated_usd"] == 0.56
    assert parent["billing"]["client"]["difference_usd"] == 0.01
    assert child["dollars"] == 0.8 and child["task_dollars"] == 0.9
    assert partial["dollars"] is None and partial["billing"]["client"]["billed_usd"] == 0.4
    assert missing["task_dollars"] is None and missing["client_reported_dollars"] == 0.9
    with pytest.raises(ValueError, match="duplicate provider request"):
        billing.join(rows, [included, included.model_copy(update={"attempt": "2"})])
    with pytest.raises(ValueError, match="exclusion"):
        billing.join(rows, [separate.model_copy(update={"includes_children": True})])
    with pytest.raises(ValueError, match="unmatched"):
        billing.join(rows[1:], [included])
    with pytest.raises(ValueError, match="duplicate attempt"):
        billing.join(rows, [included, included])


def test_unknown_request_prices() -> None:
    base = billing.Charge.model_validate(
        dict(
            request="q",
            model="m",
            tier="t",
            epoch="v",
            unit=100,
            rates={},
            tokens={},
            input_includes_reads=False,
            input_includes_writes=False,
            extra_usd=0,
        )
    )
    assert base.calculated() is None
    counts = dict(
        input_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=9, output_tokens=3
    )
    assert base.model_copy(update={"tokens": counts}).calculated() is None
    with pytest.raises(ValueError, match="cache exceeds"):
        base.model_copy(update={"tokens": counts, "input_includes_reads": True}).calculated()


def test_reconciled_report(tmp_path: Path, spec: Row) -> None:
    raw = run_cli(tmp_path, spec)
    run = tmp_path / "run"
    ledger = tmp_path / "ledger.jsonl"
    with ledger.open("w") as out:
        for r in raw:
            out.write(
                json.dumps(
                    {
                        "attempt": r["attempt"],
                        "client": {"billed_usd": "0.35", "complete": True},
                        "includes_children": True,
                        "server": {"billed_usd": "0.1", "complete": True}
                        if r["arm"] == "B"
                        else None,
                    }
                )
                + "\n"
            )
    output = subprocess.check_output(
        [sys.executable, "-m", "bench.code_billing", str(run), str(ledger)]
    )
    rows = [json.loads(line) for line in output.splitlines()]
    result = report(rows, "A", "B")["groups"]["all"]
    assert result["candidate"]["task_dollars_per_solve"] == 0.45
    assert result["baseline"]["failed"] == 1
    assert result["baseline"]["task_dollars_per_solve"] is None
    assert result["baseline"]["task_dollars"]["sum"] == 0.35
    with pytest.raises(ValueError, match="protocol"):
        report([rows[0], dict(rows[1], protocol="other")], "A", "B")


def test_index_mismatch_stops_every_arm(tmp_path: Path, spec: Row) -> None:
    spec["tasks"][0]["namespace"] = "wrong"
    study = Study.model_validate(spec)
    plan, _ = freeze(study)
    with pytest.raises(ValueError, match="index differs"):
        live.run(study, tmp_path / "out", plan["protocol"], Decimal(1))
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("failure", ["shipment", "compiler", "other_revision", "missing"])
def test_unverified_coverage_blocks_before_launch(
    tmp_path: Path, spec: Row, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    study = Study.model_validate(spec)
    plan, _ = freeze(study)
    revision = study.tasks[0].revision
    coverage = {
        "shipment": dict(commit=revision, fast=None, ready=False),
        "compiler": dict(commit=revision, fast=True, ready=False),
        "other_revision": dict(commit="0" * 40, fast=True, ready=True),
        "missing": None,
    }[failure]
    reply = dict(namespace="cart", repo="team/cart", git_head=revision, commit_coverage=coverage)
    monkeypatch.setattr(live, "post_json", lambda *a, **kw: reply)
    with pytest.raises(ValueError, match="index differs"):
        live.run(study, tmp_path / "out", plan["protocol"], Decimal(1))
    assert not (tmp_path / "out").exists()


def test_pointer_trust_and_profile_are_frozen(tmp_path: Path, spec: Row) -> None:
    spec.update(format="exec-json", arms=["B", "C"])
    with pytest.raises(ValueError, match="trust"):
        Study.model_validate(spec)
    trust = tmp_path / "trust.toml"
    trust.write_text("# reviewed")
    spec.update(pointer_trust=str(trust))
    study = Study.model_validate(spec)
    plan, _ = freeze(study)
    for arm in "BC":
        home = tmp_path / arm
        native(study, study.tasks[0], arm, home, {}, plan)
        assert (home / ".codex/hooks.json").exists() == (arm == "C")
    assert (tmp_path / "B/.codex/config.toml").read_bytes() == (
        tmp_path / "C/.codex/config.toml"
    ).read_bytes()
    trust.write_text("# changed")
    with pytest.raises(ValueError, match="trust changed"):
        native(study, study.tasks[0], "C", tmp_path / "other", {}, plan)


def test_killed_runner_keeps_started_attempt(tmp_path: Path) -> None:
    write_json(
        tmp_path / "plan.json", {"cells": [{"attempt": "a"}, {"attempt": "b"}, {"attempt": "c"}]}
    )
    (tmp_path / "b").mkdir()
    write_json(tmp_path / "b/started.json", {"attempt": "b", "arm": "A", "dollars": None})
    (tmp_path / "receipts.jsonl").write_bytes(b'{"attempt":"a","arm":"B","dollars":0.2}\n{"att')
    rows = billing.attempts(tmp_path)
    assert [r["attempt"] for r in rows] == ["a", "b"]
    assert rows[1]["state"] == "interrupted" and rows[1]["dollars"] is None
    charge = billing.Statement.model_validate(
        dict(attempt="b", client={"complete": True, "billed_usd": 0.1}, includes_children=True)
    )
    assert billing.join(rows, [charge])[1]["task_dollars"] == 0.1
    (tmp_path / "receipts.jsonl").write_bytes(b'{"attempt":"b","arm":"A","dollars":0.2}')
    assert billing.attempts(tmp_path)[0]["dollars"] == 0.2


def test_fixed_cost_uses_actual_reuse_and_needs_marginal_savings() -> None:
    plan = billing.Allocation.model_validate(
        dict(baseline="A", fixed_usd={"A": 0, "E": 1, "F": 3}, low_reuse=1, high_reuse=100)
    )
    rows: list[Row] = [
        dict(
            task="cart",
            repetition=i,
            arm=arm,
            resolved=i == 1,
            task_dollars=cost,
            query_compute_dollars=0.1,
        )
        for arm, cost in (("A", 1), ("E", 1.1), ("F", 0.6))
        for i in (1, 2)
    ]
    result = billing.loaded_cost(rows, plan)["arms"]
    assert result["E"]["break_even"] is None
    assert result["F"]["break_even"] == 8
    assert result["F"]["loaded_per_solve"] == 4.4
    assert result["F"]["loaded_per_attempt"] == {
        "actual": 2.2,
        "low_reuse": 3.7,
        "high_reuse": 0.73,
    }
    rows[0]["query_compute_dollars"] = None
    incomplete = billing.loaded_cost(rows, plan)["arms"]
    assert incomplete["A"]["loaded_per_solve"] is None
    assert incomplete["F"]["break_even"] is None


@pytest.mark.parametrize("client", ["exec-json", "stream-json"])
def test_candidate_search_policy_is_frozen_and_isolated(tmp_path, spec, client):
    profile = tmp_path / "candidate"
    (profile / "plugin").mkdir(parents=True)
    (profile / ".codex").mkdir()
    (profile / ".codex/config.toml").touch()
    (profile / "plugin/.claude-plugin").mkdir()
    (profile / "plugin/.claude-plugin/plugin.json").write_text("{}")
    candidate = dict(
        home=str(profile),
        version="1",
        tool_prefix="mcp__candidate__",
        ranking=dict(connectivity="weighted"),
    )
    spec.update(arms=["A", "F"], format=client, profiles={"F": candidate})
    with pytest.raises(ValueError, match="compact"):
        Study.model_validate(spec)
    candidate["compact"] = True
    study = Study.model_validate(spec)
    plan, _ = freeze(study)
    for cell in plan["cells"]:
        env = {}
        arm = cell["arm"]
        native(study, study.tasks[0], arm, tmp_path / arm, env, plan)
        if arm == "F":
            assert cell["candidate_search"] == candidate["ranking"]
            assert env["LOOM_PROMPT_CONNECTIVITY"] == "weighted"
            assert "LOOM_PROMPT_FOCUS" not in env
        else:
            assert "candidate_search" not in cell
            assert not any(k.startswith("LOOM_PROMPT") for k in env)
    candidate["ranking"]["focus"] = True
    with pytest.raises(ValueError):
        Study.model_validate(spec)
    candidate["ranking"] = dict(connectivity="support")
    assert freeze(Study.model_validate(spec))[0]["protocol"] != plan["protocol"]
    candidate["ranking"]["connectivity"] = "guess"
    with pytest.raises(ValueError):
        Study.model_validate(spec)
