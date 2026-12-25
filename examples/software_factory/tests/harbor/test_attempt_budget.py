"""The launcher's per-attempt cap reaches the frozen plan and every live solver session."""

import io
import json
import os
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from examples.software_factory.harbor import one_shot, study

ROOT = Path(__file__).resolve().parents[4]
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
                mock.patch.object(one_shot, "preserve_ledger"),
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
