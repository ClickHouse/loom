"""The launcher's per-attempt cap reaches the frozen plan and every live solver session,
and a session it stops is graded, kept as an agent error, recorded as budget-stopped,
leaves its session token totals unknown, counts only the tools that ran and is counted in
the run summary and attempts table."""

import csv
import io
import json
import os
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from harbor.agents.installed.base import NonZeroAgentExitCodeError
from harbor.agents.installed.claude_code import ClaudeCode
from harbor.environments.base import ExecResult
from harbor.models.trial.error_policy import policy_for
from harbor.models.trial.result import ExceptionInfo, TrialResult
from harbor.models.verifier.result import VerifierResult

from examples.software_factory.harbor import one_shot, study
from examples.software_factory.harbor.native_metrics import measurements
from examples.software_factory.harbor.native_trace import summarize

ROOT = Path(__file__).resolve().parents[4]
# What the pinned Claude Code printed when `--max-budget-usd` stopped it: the response
# that asked for a Bash call, then the result, with no tool result between them. Ids are
# zeroed; the init line and unread session fields are left out.
STOP_STREAM = Path(__file__).parent / "fixtures/claude-code-budget-stop/stream.jsonl"
STOP_COST = json.loads(STOP_STREAM.read_text().splitlines()[-1])["total_cost_usd"]
OWNER = "a" * 32
# The controller phases before `plan` in a primary run without a pilot selection.
EARLIER = (
    "runtime",
    "assets",
    "dependencies",
    "scenarios",
    "inputs",
    "primary-selection",
    "compilers",
    "native-setup",
)


class Frozen(Exception):
    pass


class AttemptBudget(TestCase):
    def test_plan_phase_freezes_the_launch_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            launch = {
                "owner": OWNER,
                "source_root": str(ROOT),
                "evaluation": "flask",
                "budget_usd": None,
                "attempt_budget_usd": "0.6",
                "containers": [{"id": "c" * 64}],
                "pilot_task": None,
            }
            (output / "launch.json").write_text(json.dumps(launch))
            phases = one_shot.Phases(output, OWNER)
            with redirect_stdout(io.StringIO()):
                for phase in EARLIER:
                    phases.run(phase, dict)
            profile = mock.Mock()
            profile.freeze_plan.side_effect = Frozen
            args = SimpleNamespace(
                command="run",
                output=output,
                source_root=ROOT,
                owner=OWNER,
                eval="flask",
                budget_usd=None,
            )
            environment = {"ANTHROPIC_API_KEY": "sk-test", "FACTORY_LOOM_PYTHON": "python3"}
            with (
                mock.patch.dict(os.environ, environment),
                mock.patch.object(one_shot, "Gateway") as gateway,
                mock.patch.object(one_shot, "Spending") as spending,
                mock.patch.object(one_shot, "Provisioner") as provisioner,
                mock.patch.object(one_shot, "profile_for", return_value=profile),
                mock.patch.object(one_shot, "spending_summary", return_value={}),
                redirect_stdout(io.StringIO()),
            ):
                os.environ.pop("HTTPS_PROXY", None)
                gateway.return_value.start.return_value = 9001
                spending.return_value.blocked = False
                provisioner.return_value.cleanup.return_value = {}
                with self.assertRaises(Frozen):
                    one_shot.execute(args)
            self.assertEqual(profile.freeze_plan.call_args.kwargs["attempt_budget_usd"], "0.6")

    def test_the_launch_arms_reach_primary_selection_and_its_judge_the_plan(self):
        cohort = ["baseline", "loom-scip", "loom-scip-memory"]
        for done, judge in ((EARLIER[:5], "off"), (EARLIER, "off"), (EARLIER, "on")):
            with self.subTest(phases=done[-1], judge=judge), tempfile.TemporaryDirectory() as root:
                output = Path(root)
                launch = {
                    "owner": OWNER,
                    "source_root": str(ROOT),
                    "evaluation": "flask",
                    "budget_usd": None,
                    "attempt_budget_usd": None,
                    "containers": [{"id": "c" * 64}],
                    "pilot_task": None,
                    "arms": cohort,
                    "blind_judge": judge,
                }
                (output / "launch.json").write_text(json.dumps(launch))
                phases = one_shot.Phases(output, OWNER)
                with redirect_stdout(io.StringIO()):
                    for phase in done:
                        phases.run(phase, dict)
                profile = mock.Mock()
                profile.freeze_plan.side_effect = Frozen
                args = SimpleNamespace(
                    command="run",
                    output=output,
                    source_root=ROOT,
                    owner=OWNER,
                    eval="flask",
                    budget_usd=None,
                )
                environment = {"ANTHROPIC_API_KEY": "sk-test", "FACTORY_LOOM_PYTHON": "python3"}
                with (
                    mock.patch.dict(os.environ, environment),
                    mock.patch.object(one_shot, "Gateway") as gateway,
                    mock.patch.object(one_shot, "Spending") as spending,
                    mock.patch.object(one_shot, "Provisioner") as provisioner,
                    mock.patch.object(one_shot, "profile_for", return_value=profile),
                    mock.patch.object(one_shot, "spending_summary", return_value={}),
                    mock.patch(
                        "examples.software_factory.harbor.pilot.select_primary",
                        side_effect=Frozen,
                    ) as select,
                    redirect_stdout(io.StringIO()),
                ):
                    os.environ.pop("HTTPS_PROXY", None)
                    gateway.return_value.start.return_value = 9001
                    spending.return_value.blocked = False
                    provisioner.return_value.cleanup.return_value = {}
                    with self.assertRaises(Frozen):
                        one_shot.execute(args)
                if done == EARLIER:
                    select.assert_not_called()
                    kwargs = profile.freeze_plan.call_args.kwargs
                    self.assertIs(kwargs["blind_judge"], judge == "on")
                else:
                    self.assertEqual(select.call_args.kwargs["arms"], tuple(cohort))

    def test_every_live_solver_session_gets_the_frozen_cap(self):
        plan = {
            "solver": {"name": "claude-code", "version": "pinned"},
            "model_id": "claude-opus-5-5",
            "attempt_budget_usd": "0.6",
        }
        agent = study.solver_agent(plan, disable_prompt_caching=False, workspace_ids=())
        self.assertEqual(agent["kwargs"], {"version": "pinned", "max_budget_usd": "0.6"})
        plan["attempt_budget_usd"] = None
        agent = study.solver_agent(plan, disable_prompt_caching=False, workspace_ids=())
        self.assertEqual(agent["kwargs"], {"version": "pinned"})

    def test_cap_renders_and_a_stop_keeps_its_cost_and_is_graded_as_an_agent_error(self):
        with tempfile.TemporaryDirectory() as directory:
            agent = ClaudeCode(
                logs_dir=Path(directory),
                model_name="anthropic/claude-opus-5-5",
                version="2.1.326",
                max_budget_usd="0.6",
            )
            self.assertIn("--max-budget-usd 0.6", agent.build_cli_flags())
            error = agent._classify_exec_error(
                "claude --verbose --output-format=stream-json --print",
                ExecResult(stdout=STOP_STREAM.read_text(), stderr="", return_code=1),
            )
            # Harbor takes the attempt's cost from the stopped session's result.
            (Path(directory) / "claude-code.txt").write_text(STOP_STREAM.read_text())
            self.assertEqual(agent._parse_total_cost_from_stream_json(), STOP_COST)
        self.assertIs(type(error), NonZeroAgentExitCodeError)
        policy = policy_for(type(error).__name__)
        self.assertTrue(policy.should_grade)
        slot = {
            "order": 0,
            "task_id": "task",
            "mode": "baseline",
            "arm": "baseline",
            "index_tier": None,
            "memory_enabled": False,
            "repeat": 0,
        }
        # Harbor's own trial model decides whether the stored reward is valid.
        trial = TrialResult.model_construct(
            exception_info=ExceptionInfo.from_exception(error),
            verifier_result=VerifierResult(rewards={"reward": 0}),
        )
        self.assertTrue(trial.reward_valid)
        raw = {
            "agent_info": {"name": "claude-code"},
            "exception_info": trial.exception_info.model_dump(mode="json"),
            "reward_valid": trial.reward_valid,
            "verifier_result": trial.verifier_result.model_dump(mode="json"),
            "started_at": "2000-01-01T00:00:00+00:00",
            "finished_at": "2000-01-01T00:01:00+00:00",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(study, "measurements", return_value={"loom_tool_calls": 0}),
        ):
            result = study.result_record(
                slot, raw, Path(directory), task_kind="task", model_id="claude-opus-5-5"
            )
        self.assertEqual(result["status"], "agent_error")
        self.assertTrue(result["harbor_reward_valid"])

    def test_run_summary_and_attempts_table_count_budget_stops(self):
        records = [
            {
                "resolved": False,
                "harbor_reward_valid": True,
                "end_to_end_s": 60.0,
                "generation_cost_usd": STOP_COST,
                "budget_stopped": stopped,
            }
            for stopped in (True, False, None)
        ]
        self.assertEqual(study.arm_summary(records)["budget_stopped"], 1)
        protocol = {
            "schedule": [
                {"order": order, "task_id": "task", "arm": "baseline", "repeat": order}
                for order in range(3)
            ]
        }
        entries = [{"order": order, "result": record} for order, record in enumerate(records)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "attempts.csv"
            study.write_attempts(path, protocol, entries)
            rows = list(csv.DictReader(path.read_text().splitlines()))
        self.assertEqual([row["budget_stopped"] for row in rows], ["True", "False", ""])

    def test_budget_stop_is_recorded_and_leaves_its_session_token_totals_unknown(self):
        # The fixture came from the pinned version; a new pin needs a new capture.
        solver = json.loads((ROOT / "examples/software_factory/harbor/agent.json").read_text())
        self.assertEqual(solver["version"], "2.1.326")
        with tempfile.TemporaryDirectory() as directory:
            trial = Path(directory)
            (trial / "agent").mkdir()
            (trial / "agent/claude-code.txt").write_text(STOP_STREAM.read_text())
            row = measurements({}, trial)
            requests = summarize(trial)["calls"]
            # Without a result event, whether the session stopped stays unknown.
            response = STOP_STREAM.read_text().splitlines()[0]
            (trial / "agent/claude-code.txt").write_text(response + "\n")
            self.assertIsNone(measurements({}, trial)["budget_stopped"])
        self.assertIs(row["budget_stopped"], True)
        self.assertIsNone(row["solver_token_source"])
        for key in ("model_input_tokens", "model_output_tokens", "model_total_tokens"):
            self.assertIsNone(row[key])
        # The first prompt's counts come from the response, not the result.
        self.assertEqual(row["first_cache_read_tokens"], 0)
        self.assertEqual(row["first_cache_write_tokens"], 17610)
        self.assertEqual(row["first_prompt_input_tokens"], 17612)
        # The Bash request never ran, so it is kept as a request and not counted as a call.
        self.assertEqual([(r["tool"], r["call_counted"]) for r in requests], [("Bash", False)])
        self.assertEqual(row["tool_calls_main"], 0)

    def test_budget_stop_counts_only_the_tools_that_ran(self):
        # The pinned CLI stopped before it ran the tool its last response asked for.
        def call(identifier):
            return {
                "tool_call_id": identifier,
                "function_name": "mcp__loom__loom_code_search",
                "arguments": {},
            }

        # The trajectory leaves out ran's observation, so only the main stream records its
        # result. The helper calls stand for a subagent's, which only the trajectory records.
        trajectory = {
            "agent": {"name": "claude-code", "version": "2.1.326"},
            "steps": [
                {"step_id": 1, "source": "agent", "tool_calls": [call("ran"), call("asked")]},
                {
                    "step_id": 2,
                    "source": "agent",
                    "tool_calls": [call("helper-ran")],
                    "observation": {"results": [{"source_call_id": "helper-ran", "content": "{}"}]},
                },
                {"step_id": 3, "source": "agent", "tool_calls": [call("helper-asked")]},
            ],
        }
        # The main CLI stream holds the same two requests and the one reply.
        requests = {
            "type": "assistant",
            "message": {
                "id": "response",
                "content": [
                    {"type": "tool_use", "id": key, "name": "mcp__loom__loom_code_search"}
                    for key in ("ran", "asked")
                ],
            },
        }
        reply = {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "ran",
                        "content": json.dumps({"matches": [{"text": "line"}]}),
                    }
                ]
            },
        }
        events = "\n".join(json.dumps(event) for event in (requests, reply))
        stopped = STOP_STREAM.read_text().splitlines()[-1]
        finished = json.dumps({"type": "result", "subtype": "success", "usage": {}})
        # Without a stop, unanswered calls count and leave the content totals unknown.
        cases = ((stopped, 2, 1, 4, False), (finished, 4, 2, None, True))
        for result, total, calls, match_chars, asked_counted in cases:
            with tempfile.TemporaryDirectory() as directory:
                trial = Path(directory)
                (trial / "agent").mkdir()
                (trial / "agent/trajectory.json").write_text(json.dumps(trajectory))
                (trial / "agent/claude-code.txt").write_text(events + "\n" + result)
                row = measurements({}, trial)
                recorded = summarize(trial)["calls"]
            # Both requests stay in the per-call diagnostics and request metrics.
            self.assertEqual([entry["tool_call_id"] for entry in recorded], ["ran", "asked"])
            self.assertEqual([entry["call_counted"] for entry in recorded], [True, asked_counted])
            self.assertEqual(row["parallel_tool_groups_main"], 1)
            self.assertEqual(row["tool_total_requests"], total)
            self.assertEqual(row["loom_tool_calls"], total)
            self.assertEqual(row["tool_calls_main"], calls)
            self.assertEqual(row["loom_calls_main"], calls)
            self.assertEqual(row["loom_match_chars_main"], match_chars)
