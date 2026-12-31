"""A primary run stops before a live attempt or judge pair that could pass its
--max-spend-usd, and writes its spending summary where any user can read it."""

import io
import json
import os
import stat
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from examples.software_factory.harbor import one_shot, study
from examples.software_factory.harbor.spending import PER_ATTEMPT_HIGH_USD

ROOT = Path(__file__).resolve().parents[4]
OWNER = "a" * 32
# The controller phases before `live` in a primary run without a pilot selection.
DONE = (
    "runtime",
    "assets",
    "dependencies",
    "scenarios",
    "inputs",
    "primary-selection",
    "compilers",
    "native-setup",
)


def meter(spent=0.0, pending=0.0):
    fake = mock.Mock(blocked=False)
    fake.summary.return_value = {
        "spent_usd": spent,
        "pending_reserved_usd": pending,
        "complete": True,
    }
    return fake


class SpendCap(TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.study = self.output / "study"
        (self.study / "judgements").mkdir(parents=True)
        (self.study / "protocol.json").write_text(json.dumps({"schedule": [{}, {}, {}]}))

    def attempts(self, *costs):
        entries = [{"result": {"generation_cost_usd": cost}} for cost in costs]
        (self.study / "live-attempts.json").write_text(json.dumps(entries))

    def test_cap_counts_spend_so_far_and_unknown_costs_at_the_high_figure(self):
        self.attempts(0.2, None)
        # Gateway 0.15, one known attempt 0.2, one unknown attempt at the high figure.
        spent = 0.15 + 0.2 + PER_ATTEMPT_HIGH_USD
        fake = meter(spent=0.1, pending=0.05)
        # The cap must hold the spend so far and one more attempt at the high figure.
        enough = spent + PER_ATTEMPT_HIGH_USD
        one_shot.check_spend_cap(fake, self.output, f"{enough + 0.01:.2f}")
        with self.assertRaisesRegex(PermissionError, rf"\${spent:.2f} spent"):
            one_shot.check_spend_cap(fake, self.output, f"{enough - 0.01:.2f}")
        # A judge pair without a cost also counts at the high figure.
        (self.study / "judgements/pair-00.json").write_text("{}")
        summary = one_shot.spending_summary(fake, self.output)
        self.assertEqual(summary["native_judge"]["unknown_cost_pairs"], 1)
        with self.assertRaises(PermissionError):
            one_shot.check_spend_cap(fake, self.output, f"{enough + 0.01:.2f}")
        (self.study / "judgements/pair-00.json").write_text('{"generation_cost_usd": 0.19}')
        one_shot.check_spend_cap(fake, self.output, f"{enough + 0.2:.2f}")

    def test_summary_is_readable_by_every_user_under_a_private_umask(self):
        path = self.output / "spending-summary.json"
        previous = os.umask(0o077)
        try:
            one_shot.publish_spending(path, {"total_provider_cost_usd": 1.09})
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        self.assertEqual(json.loads(path.read_text()), {"total_provider_cost_usd": 1.09})

    def test_live_phase_gets_the_cap_check_and_the_summary_after_an_early_publish(self):
        launch = {
            "owner": OWNER,
            "source_root": str(ROOT),
            "evaluation": "flask",
            "budget_usd": None,
            "attempt_budget_usd": None,
            "max_spend_usd": "2",
            "containers": [{"id": "c" * 64}],
            "pilot_task": None,
            "loom_schema_profile": "standard",
        }
        (self.output / "launch.json").write_text(json.dumps(launch))
        protocol = self.output / "protocol.json"
        protocol.write_text("{}")
        phases = one_shot.Phases(self.output, OWNER)
        with redirect_stdout(io.StringIO()):
            for phase in DONE:
                phases.run(phase, dict)
            for phase in ("plan", "harbor"):
                phases.run(phase, lambda: one_shot.protocol_receipt(protocol))
            for phase in ("base", "reference"):
                phases.run(phase, dict)
        summary = self.output / "spending-summary.json"
        seen = {}

        async def live(protocol_path, kind, *, spend_check, publish, **kwargs):
            # The run published before any provider request.
            seen["early"] = summary.exists()
            summary.unlink()
            publish()
            seen["published"] = summary.exists()
            # No spend yet, but one attempt at the high figure passes the $2 cap.
            spend_check()

        args = SimpleNamespace(
            command="run",
            output=self.output,
            source_root=ROOT,
            owner=OWNER,
            eval="flask",
            budget_usd=None,
        )
        environment = {"ANTHROPIC_API_KEY": "sk-test", "FACTORY_LOOM_PYTHON": "python3"}
        with (
            mock.patch.dict(os.environ, environment),
            mock.patch.object(one_shot, "Gateway") as gateway,
            mock.patch.object(one_shot, "Spending", return_value=meter()),
            mock.patch.object(one_shot, "Provisioner") as provisioner,
            mock.patch.object(one_shot, "profile_for"),
            mock.patch.object(one_shot, "preserve_ledger"),
            mock.patch.object(study, "run", side_effect=live),
            redirect_stdout(io.StringIO()),
        ):
            os.environ.pop("HTTPS_PROXY", None)
            gateway.return_value.start.return_value = 9001
            provisioner.return_value.cleanup.return_value = {}
            with self.assertRaisesRegex(PermissionError, "could pass --max-spend-usd 2"):
                one_shot.execute(args)
        self.assertEqual(seen, {"early": True, "published": True})
        self.assertEqual(stat.S_IMODE(summary.stat().st_mode), 0o644)
        self.assertEqual(json.loads(summary.read_text())["native_solver"]["observed_attempts"], 0)
