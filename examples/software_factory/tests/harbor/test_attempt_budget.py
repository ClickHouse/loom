"""The launcher's per-attempt cap reaches the frozen plan and every live solver session,
and a session it stops is graded, kept as an agent error, recorded as budget-stopped,
leaves its session token totals unknown and counts only the tools that ran."""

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
# The result event the pinned Claude Code printed when `--max-budget-usd` stopped it.
STOP_RESULT = Path(__file__).parent / "fixtures/claude-code-budget-stop/result.jsonl"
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
                "loom_schema_profile": "standard",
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

    def test_budget_stop_is_graded_and_kept_as_an_agent_error(self):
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
                ExecResult(stdout=STOP_RESULT.read_text(), stderr="", return_code=1),
            )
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

    def test_budget_stop_is_recorded_and_leaves_its_session_token_totals_unknown(self):
        # The fixture came from the pinned version; a new pin needs a new capture.
        solver = json.loads((ROOT / "examples/software_factory/harbor/agent.json").read_text())
        self.assertEqual(solver["version"], "2.1.326")
        with tempfile.TemporaryDirectory() as directory:
            trial = Path(directory)
            (trial / "agent").mkdir()
            (trial / "agent/claude-code.txt").write_text(STOP_RESULT.read_text())
            row = measurements({}, trial)
        self.assertIs(row["budget_stopped"], True)
        self.assertIsNone(row["solver_token_source"])
        for key in ("model_input_tokens", "model_output_tokens", "model_total_tokens"):
            self.assertIsNone(row[key])

    def test_budget_stop_counts_only_the_tools_that_ran(self):
        # The pinned CLI stopped before it ran the tool its last response asked for.
        def call(identifier):
            return {
                "tool_call_id": identifier,
                "function_name": "mcp__loom__loom_code_search",
                "arguments": {},
            }

        # Harbor leaves out the observation of a call with empty output, so the main
        # stream's results decide which requests ran.
        trajectory = {
            "agent": {"name": "claude-code", "version": "2.1.326"},
            "steps": [
                {"step_id": 1, "source": "agent", "tool_calls": [call("ran"), call("asked")]}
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
        finished = json.dumps({"type": "result", "subtype": "success", "usage": {}})
        # Without a stop, the unanswered call counts and leaves the content totals unknown.
        for result, calls, match_chars in ((STOP_RESULT.read_text(), 1, 4), (finished, 2, None)):
            with tempfile.TemporaryDirectory() as directory:
                trial = Path(directory)
                (trial / "agent").mkdir()
                (trial / "agent/trajectory.json").write_text(json.dumps(trajectory))
                (trial / "agent/claude-code.txt").write_text(events + "\n" + result)
                row = measurements({}, trial)
                recorded = summarize(trial)["calls"]
            # Both requests stay in the per-call diagnostics and request metrics.
            self.assertEqual([entry["tool_call_id"] for entry in recorded], ["ran", "asked"])
            self.assertEqual([entry["call_counted"] for entry in recorded], [True, calls == 2])
            self.assertEqual(row["parallel_tool_groups_main"], 1)
            self.assertEqual(row["tool_total_requests"], calls)
            self.assertEqual(row["loom_tool_calls"], calls)
            self.assertEqual(row["tool_calls_main"], calls)
            self.assertEqual(row["loom_calls_main"], calls)
            self.assertEqual(row["loom_match_chars_main"], match_chars)
