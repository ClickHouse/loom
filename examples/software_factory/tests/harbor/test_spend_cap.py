"""A primary run stops before a live attempt or blind judgment that could pass its
--max-spend-usd, and writes its spending summary where the launching user can read it."""

import asyncio
import io
import json
import os
import stat
import sys
import tempfile
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from examples.software_factory.harbor import one_shot, study
from examples.software_factory.harbor.pricing import PER_ATTEMPT_HIGH_USD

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
        with self.assertRaisesRegex(one_shot.SpendCapReached, rf"\${spent:.2f} spent"):
            one_shot.check_spend_cap(fake, self.output, f"{enough - 0.01:.2f}")
        # A blind judgment without a cost also counts at the high figure.
        (self.study / "judgements/pair-00.json").write_text("{}")
        summary = one_shot.spending_summary(fake, self.output)
        self.assertEqual(summary["native_judge"]["unknown_cost_pairs"], 1)
        with self.assertRaises(one_shot.SpendCapReached):
            one_shot.check_spend_cap(fake, self.output, f"{enough + 0.01:.2f}")
        (self.study / "judgements/pair-00.json").write_text('{"generation_cost_usd": 0.19}')
        one_shot.check_spend_cap(fake, self.output, f"{enough + 0.2:.2f}")

    def test_with_the_judge_off_the_summary_and_cap_count_attempts_alone(self):
        protocol = {"schedule": [{}, {}, {}], "judge": {"enabled": False}}
        (self.study / "protocol.json").write_text(json.dumps(protocol))
        (self.study / "judgements").rmdir()
        self.attempts(0.2, 0.3, 0.25)
        fake = meter(spent=0.1)
        summary = one_shot.spending_summary(fake, self.output)
        self.assertEqual(
            summary["native_judge"],
            {
                "status": "disabled",
                "known_cost_pairs": 0,
                "unknown_cost_pairs": 0,
                "reported_cost_usd": None,
            },
        )
        self.assertAlmostEqual(summary["total_provider_cost_usd"], 0.85)
        enough = 0.85 + PER_ATTEMPT_HIGH_USD
        one_shot.check_spend_cap(fake, self.output, f"{enough + 0.01:.2f}")
        with self.assertRaisesRegex(one_shot.SpendCapReached, r"\$0.85 spent"):
            one_shot.check_spend_cap(fake, self.output, f"{enough - 0.01:.2f}")

    def test_summary_is_readable_by_the_launching_user_under_a_private_umask(self):
        path = self.output / "spending-summary.json"
        renames, rename = [], Path.replace

        def replace(source, target):
            renames.append((Path(target).name, stat.S_IMODE(source.stat().st_mode)))
            return rename(source, target)

        previous = os.umask(0o077)
        try:
            with mock.patch.object(Path, "replace", replace):
                one_shot.publish_spending(path, {"total_provider_cost_usd": 1.09})
        finally:
            os.umask(previous)
        # Already readable when it takes the summary's name.
        self.assertEqual(renames[-1], ("spending-summary.json", 0o644))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        self.assertEqual(json.loads(path.read_text()), {"total_provider_cost_usd": 1.09})
        files = [item.name for item in self.output.iterdir() if item.is_file()]
        self.assertEqual(files, ["spending-summary.json"])

    def test_live_phase_gets_the_cap_check_and_the_summary_after_an_early_publish(self):
        launch = {
            "owner": OWNER,
            "source_root": str(ROOT),
            "evaluation": "flask",
            "budget_usd": None,
            "attempt_budget_usd": None,
            "max_spend_usd": "4",
            "containers": [{"id": "c" * 64}],
            "pilot_task": None,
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

        def start_gateway():
            # No provider request can go out before the gateway starts.
            seen["before_gateway"] = summary.exists()
            return 9001

        async def live(protocol_path, kind, *, spend_check, publish, **kwargs):
            summary.unlink()
            publish()
            seen["published"] = summary.exists()
            # Setup spent $0.50, so one attempt at the high figure passes the $4 cap.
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
            mock.patch.object(one_shot, "Spending", return_value=meter(spent=0.5)),
            mock.patch.object(one_shot, "Provisioner") as provisioner,
            mock.patch.object(one_shot, "profile_for"),
            mock.patch.object(one_shot, "preserve_ledger"),
            mock.patch.object(study, "run", side_effect=live),
            redirect_stdout(io.StringIO()),
        ):
            os.environ.pop("HTTPS_PROXY", None)
            gateway.return_value.start.side_effect = start_gateway
            provisioner.return_value.cleanup.return_value = {}
            with self.assertRaisesRegex(one_shot.SpendCapReached, "could pass --max-spend-usd 4"):
                one_shot.execute(args)
        self.assertEqual(seen, {"before_gateway": True, "published": True})
        self.assertEqual(stat.S_IMODE(summary.stat().st_mode), 0o644)
        self.assertEqual(json.loads(summary.read_text())["native_solver"]["observed_attempts"], 0)

    def test_only_the_primary_study_measures_its_baseline_when_it_prepares(self):
        class Prepared(Exception):
            pass

        environment = {"ANTHROPIC_API_KEY": "sk-test", "FACTORY_LOOM_PYTHON": "python3"}
        for study_name, measured in (("primary", True), ("corrections", False)):
            output = self.output / study_name
            output.mkdir()
            launch = {
                "owner": OWNER,
                "source_root": str(ROOT),
                "evaluation": "flask",
                "budget_usd": None,
                "attempt_budget_usd": None,
                "containers": [{"id": "c" * 64}],
                "pilot_task": None,
                "study": study_name,
            }
            (output / "launch.json").write_text(json.dumps(launch))
            protocol = output / "protocol.json"
            protocol.write_text("{}")
            phases = one_shot.Phases(output, OWNER)
            with redirect_stdout(io.StringIO()):
                for phase in DONE:
                    phases.run(phase, dict)
                phases.run("plan", lambda protocol=protocol: one_shot.protocol_receipt(protocol))
            args = SimpleNamespace(
                command="run",
                output=output,
                source_root=ROOT,
                owner=OWNER,
                eval="flask",
                budget_usd=None,
            )
            prepare = mock.Mock(side_effect=Prepared)
            with (
                self.subTest(study_name),
                mock.patch.dict(os.environ, environment),
                mock.patch.object(one_shot, "Gateway"),
                mock.patch.object(one_shot, "Spending", return_value=meter()),
                mock.patch.object(one_shot, "Provisioner") as provisioner,
                mock.patch.object(one_shot, "profile_for"),
                mock.patch.object(one_shot, "preserve_ledger"),
                mock.patch("examples.software_factory.harbor.corrections.require_conventions"),
                mock.patch.object(study, "prepare", prepare),
                redirect_stdout(io.StringIO()),
                self.assertRaises(Prepared),
            ):
                os.environ.pop("HTTPS_PROXY", None)
                provisioner.return_value.cleanup.return_value = {}
                one_shot.execute(args)
            runner = prepare.call_args.kwargs["measurement_runner"]
            self.assertIs(runner, provisioner.return_value if measured else None)

    def test_main_reports_a_cap_stop_inside_harbor_groups_as_a_stop(self):
        argv = ["one_shot", "run", "--output", "o", "--source-root", "s", "--owner", OWNER]
        argv += ["--eval", "flask"]
        reason = "$4.00 spent; one more attempt or blind judgment could pass --max-spend-usd 5"
        cases = (
            (lambda: one_shot.SpendCapReached(reason), 3, {"reason": reason}),
            (
                lambda: ExceptionGroup(
                    "job", [ExceptionGroup("trials", [one_shot.SpendCapReached(reason)])]
                ),
                3,
                {"reason": reason},
            ),
            (lambda: ValueError("payload"), 1, {"error_type": "ValueError"}),
        )
        for raised, code, fields in cases:
            stderr = io.StringIO()
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(one_shot, "execute", side_effect=raised()),
                mock.patch.object(one_shot.signal, "signal"),
                redirect_stderr(stderr),
                self.assertRaises(SystemExit) as exited,
            ):
                one_shot.main()
            self.assertEqual(exited.exception.code, code)
            self.assertEqual(json.loads(stderr.getvalue()), {"state": "stopped", **fields})

    def test_judge_command_checks_the_cap_before_each_pair_and_publishes(self):
        protocol = self.study / "protocol.json"
        frozen = {"schedule": [{}, {}, {}], "output_root": str(self.study), "model_id": "m"}
        protocol.write_text(json.dumps(frozen))
        (self.output / "spending.jsonl").write_text("")
        launch = {"budget_usd": None, "source_root": str(ROOT), "max_spend_usd": "4"}
        (self.output / "launch.json").write_text(json.dumps(launch))
        self.attempts()
        summary = self.output / "spending-summary.json"
        seen = {}

        def judging(protocol, entries, *, meter, on_update, before_pair):
            on_update()
            seen["published"] = summary.exists()
            before_pair()

        with (
            mock.patch.object(sys, "argv", ["study", "judge", "--protocol", str(protocol)]),
            mock.patch.object(study, "verify"),
            mock.patch.object(study, "fairness_status", return_value=True),
            mock.patch.object(study, "Spending", return_value=meter(spent=0.5)),
            mock.patch.object(study, "native_model"),
            mock.patch.object(study, "export", return_value={}),
            mock.patch.object(study, "run_judging", side_effect=judging),
            self.assertRaisesRegex(one_shot.SpendCapReached, "could pass --max-spend-usd 4"),
        ):
            study.main()
        self.assertEqual(seen, {"published": True})

    def test_judge_command_refuses_a_study_that_froze_the_judge_off(self):
        protocol = self.study / "protocol.json"
        frozen = {"schedule": [{}], "output_root": str(self.study), "judge": {"enabled": False}}
        protocol.write_text(json.dumps(frozen))
        self.attempts()
        with (
            mock.patch.object(sys, "argv", ["study", "judge", "--protocol", str(protocol)]),
            mock.patch.object(study, "verify"),
            mock.patch.object(study, "fairness_status", return_value=True),
            mock.patch.object(study, "run_judging") as judging,
            self.assertRaisesRegex(PermissionError, "froze the blind judge off"),
        ):
            study.main()
        judging.assert_not_called()
        self.assertFalse((self.output / "spending-summary.json").exists())


class FakeJob:
    """Harbor's job as `study.run` drives it: each trial's start hook, then its end hook."""

    def __init__(self, config, trials):
        self.config, self.trials = config, trials

    def on_trial_started(self, hook):
        self.started = hook
        return self

    def on_trial_ended(self, hook):
        self.ended = hook
        return self

    async def run(self):
        for task in self.config.tasks:
            name = "trial-" + task.path.name
            (self.trials / name).mkdir(parents=True, exist_ok=True)
            now = datetime.now(UTC)
            event = SimpleNamespace(
                trial_name=name,
                config=SimpleNamespace(
                    task=SimpleNamespace(path=task.path), trials_dir=self.trials
                ),
                result=SimpleNamespace(
                    started_at=now, finished_at=now, reward_valid=True, verifier_result=None
                ),
            )
            await self.started(event)
            await self.ended(event)


class LiveJobSpendHooks(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = root / "study"
        self.output.mkdir()
        self.trials = root / "trials"
        self.events = []
        self.wait = mock.AsyncMock()

    def run_job(self, kind, *, stop_at=None, cache=False, judge=True):
        protocol = {
            "output_root": str(self.output),
            "schedule": [{"arm": "baseline"}, {"arm": "loom-scip"}],
            "server_container": "c" * 64,
        }
        if not judge:
            protocol["judge"] = {"enabled": False}
        if cache:
            protocol["prompt_cache_isolation"] = "provider-expiry-between-attempts"
        path = self.output / "protocol.json"
        path.write_text(json.dumps(protocol))
        for name in (kind + "-job.json", "index-content.json", "live-attempts.json"):
            (self.output / name).write_text("{}" if name != "live-attempts.json" else "[]")
        tasks = [SimpleNamespace(path=Path(f"slot-{order:02d}")) for order in (0, 1)]
        config = SimpleNamespace(
            n_concurrent_trials=1, retry=SimpleNamespace(max_retries=0), tasks=tasks
        )

        def check():
            self.events.append("check")
            if self.events.count("check") == stop_at:
                raise one_shot.SpendCapReached("cap")

        def judging(protocol, entries, *, meter, on_update, before_pair):
            self.judged = before_pair
            before_pair()
            on_update()

        harbor = "examples.software_factory.harbor"
        with (
            mock.patch.object(study, "verify"),
            mock.patch.object(study, "verify_qualifications"),
            mock.patch.object(study, "load_credentials"),
            mock.patch.object(study, "JobConfig", SimpleNamespace(model_validate=lambda _: config)),
            mock.patch.object(
                study,
                "Job",
                SimpleNamespace(
                    create=mock.AsyncMock(return_value=FakeJob(config, self.trials / kind))
                ),
            ),
            mock.patch.object(study, "snapshot", return_value={}),
            mock.patch.object(study, "select_snapshot", return_value={}),
            mock.patch.object(study, "selected_scopes", return_value=[]),
            mock.patch.object(study, "solver_environment", nullcontext),
            mock.patch.object(study, "export", return_value={"fairness_verified": True}),
            mock.patch.object(study, "audit_provider_costs"),
            mock.patch.object(study, "audit_fairness"),
            # With the judge off the study's own run_judging returns before any work.
            mock.patch.object(study, "run_judging", side_effect=judging)
            if judge
            else nullcontext(),
            mock.patch.object(study, "wait_for_expiry", self.wait),
            mock.patch(harbor + ".native_trace.summarize", return_value={}),
            mock.patch(harbor + ".native_metrics.capture_turn_usage"),
            mock.patch(harbor + ".trace_capture.capture_or_report"),
            redirect_stdout(io.StringIO()),
        ):
            self.check = check
            return asyncio.run(
                study.run(
                    path,
                    kind,
                    spend_check=check,
                    publish=lambda: self.events.append("publish"),
                )
            )

    def intents(self):
        return sorted(path.name for path in self.output.glob("live-intent-*.json"))

    def test_live_job_checks_before_each_attempt_and_pair_and_publishes_after_each(self):
        self.run_job("live")
        # Published at the start, then checked before and published after each attempt,
        # then the same for the blind judgment.
        self.assertEqual(self.events, ["publish", *["check", "publish"] * 3])
        self.assertIs(self.judged, self.check)
        self.assertEqual(self.intents(), ["live-intent-00.json", "live-intent-01.json"])

    def test_with_the_judge_off_the_live_job_ends_after_its_attempts(self):
        self.run_job("live", judge=False)
        self.assertEqual(self.events, ["publish", *["check", "publish"] * 2])
        self.assertFalse((self.output / "judgements").exists())

    def test_a_cap_stop_comes_before_the_attempt_intent(self):
        with self.assertRaisesRegex(one_shot.SpendCapReached, "cap"):
            self.run_job("live", stop_at=2)
        self.assertEqual(self.events, ["publish", "check", "publish", "check"])
        self.assertEqual(self.intents(), ["live-intent-00.json"])

    def test_a_cap_stop_comes_before_each_cache_expiry_wait(self):
        # Checks: before the first wait, at the first start, before the second wait.
        for stop_at, waits, intents in ((1, 0, []), (3, 1, ["live-intent-00.json"])):
            self.events.clear()
            self.wait.reset_mock()
            for path in self.output.glob("live-intent-*.json"):
                path.unlink()
            with self.assertRaisesRegex(one_shot.SpendCapReached, "cap"):
                self.run_job("live", stop_at=stop_at, cache=True)
            self.assertEqual(self.wait.await_count, waits)
            self.assertEqual(self.intents(), intents)

    def test_oracle_jobs_never_check_or_publish(self):
        for kind in ("base", "reference"):
            self.run_job(kind, stop_at=1)
        self.assertEqual(self.events, [])
