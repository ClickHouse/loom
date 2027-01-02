"""Native comparison views preserve measured trials and represent pending cells."""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from harbor.models.job.config import JobConfig
from harbor.models.job.result import JobResult, JobStats
from harbor.models.trial.result import TrialResult

from examples.software_factory.factory.model import digest
from examples.software_factory.harbor.arms import PRIMARY
from examples.software_factory.harbor.reporting import PRIMARY_VIEWS, generate_reports


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


def read(path):
    return json.loads(path.read_text())


def hashes(folder):
    return {
        str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in folder.rglob("*")
        if p.is_file()
    }


class HarborReporting(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "study"
        self.source = self.root / "jobs/live"
        self.start = datetime(2000, 1, 1, tzinfo=UTC)
        self.source_id = uuid5(NAMESPACE_URL, "fixture-study")
        self.tasks = ["scenario-a", "scenario-b", "scenario-c"]
        self.build(tuple(PRIMARY_VIEWS))

    def build(self, arms):
        """A live job scheduled over `arms`, with no trial yet."""
        self.entries, self.raw, self.locks = [], [], []
        schedule = []
        for repeat in range(3):
            for task in self.tasks:
                for arm in arms:
                    schedule.append(
                        {
                            "order": len(schedule),
                            "task_id": task,
                            "repeat": repeat,
                            "arm": arm,
                            **PRIMARY[arm].identity(),
                        }
                    )
        self.protocol = {
            "suite": {"adapter": "examples.software_factory.evals.flask.profile"},
            "output_root": str(self.root),
            "attempt_budget_usd": None,
            "reporting": {"publish_charts": False},
            "schedule": schedule,
            "historical_manifest": str(self.root / "historical.json"),
            "harbor_specs": {
                task: {"source_sha256": "a" * 64, "grader_sha256": "b" * 64} for task in self.tasks
            },
            "cost_basis": {"type": "fixture generation estimate", "infrastructure": "unknown"},
            "neutral_guidance": {
                "tolerance": 0.02,
                "tasks": {
                    task: {
                        "target_request_chars": 15000.0,
                        "arms": {
                            "loom-scip": {"tool_chars": 9000},
                            "loom-scip-memory": {"tool_chars": 9100},
                        },
                        "baseline": {"request_chars": 15100, "tool_chars": 2000},
                        "difference": 15100 / 15000 - 1,
                    }
                    for task in self.tasks
                },
            },
        }
        write(
            self.root / "historical.json",
            {"tasks": [{"task_id": task, "base_commit": "c" * 40} for task in self.tasks]},
        )
        self.config = JobConfig.model_validate(
            {
                "job_name": "live",
                "jobs_dir": str(self.root / "jobs"),
                "n_concurrent_trials": 1,
                "agents": [{"import_path": "fixture:Agent", "model_name": "fixture-model"}],
                "tasks": [
                    {"path": str(self.root / "tasks" / f"slot-{s['order']:02d}")} for s in schedule
                ],
            }
        ).model_dump(mode="json")
        write(self.source / "config.json", self.config)
        self.sync_job()

    def sync_job(self):
        results = [TrialResult.model_validate(r) for r in self.raw]
        total = len(self.protocol["schedule"])
        aggregate = JobResult(
            id=self.source_id,
            started_at=self.start,
            updated_at=self.start + timedelta(seconds=len(results) * 50),
            finished_at=self.start + timedelta(seconds=2000) if len(results) == total else None,
            n_total_trials=total,
            stats=JobStats.from_trial_results(results, n_total_trials=total),
        )
        write(self.source / "result.json", aggregate.model_dump(mode="json"))
        write(
            self.source / "lock.json",
            {
                "schema_version": 3,
                "created_at": self.start.isoformat(),
                "harbor": {"version": "0.27.0"},
                "n_concurrent_trials": 1,
                "retry": {"max_retries": 0},
                "trials": self.locks,
            },
        )

    def add(self, count=1, *, unknown_cost=False):
        totals = {
            "baseline": 0.0876721,
            "loom-treesitter": 0.0875002,
            "loom-scip": 0.0856215,
            "loom-treesitter-memory": 0.09,
            "loom-scip-memory": 0.08,
        }
        successes = {
            "baseline": 3,
            "loom-treesitter": 6,
            "loom-scip": 5,
            "loom-treesitter-memory": 7,
            "loom-scip-memory": 8,
        }
        for _ in range(count):
            order = len(self.entries)
            slot = self.protocol["schedule"][order]
            ordinal = self.tasks.index(slot["task_id"]) * 3 + slot["repeat"]
            passed = ordinal < successes[slot["arm"]]
            cost = None if unknown_cost else totals[slot["arm"]] / 9
            folder = self.source / f"trial-{order:02d}"
            task_config = self.config["tasks"][order]
            trial_config = {
                "task": task_config,
                "trial_name": folder.name,
                "trials_dir": str(self.source),
                "job_id": str(self.source_id),
                "agent": self.config["agents"][0],
            }
            raw = TrialResult.model_validate(
                {
                    "id": str(uuid5(self.source_id, str(order))),
                    "task_name": f"slot-{order:02d}",
                    "trial_name": folder.name,
                    "trial_uri": folder.as_uri(),
                    "task_id": task_config,
                    "task_checksum": hashlib.sha256(str(order).encode()).hexdigest(),
                    "config": trial_config,
                    "agent_info": {
                        "name": "factory",
                        "version": "fixture",
                        "model_info": {"name": "fixture-model"},
                    },
                    "agent_result": {
                        "cost_usd": cost,
                        "n_input_tokens": 100,
                        "n_output_tokens": 20,
                        "n_cache_tokens": 0,
                    },
                    "verifier_result": {"rewards": {"reward": int(passed)}},
                    "started_at": self.start + timedelta(seconds=order * 50),
                    "finished_at": self.start + timedelta(seconds=order * 50 + 36),
                }
            ).model_dump(mode="json")
            lock = {
                "schema_version": 2,
                "task": {
                    "name": raw["task_name"],
                    "type": "local",
                    "digest": "sha256:" + raw["task_checksum"],
                    "path": task_config["path"],
                },
                "agent": self.config["agents"][0],
                "environment": {"type": "docker"},
                "verifier": {"disable": False, "environment_mode": "separate"},
            }
            for name, value in {
                "result.json": raw,
                "config.json": raw["config"],
                "lock.json": lock,
                "agent/trajectory.json": {"fixture": order},
                "agent/factory-result.json": {"resolved": passed},
                "verifier/grade.json": {"passed": passed},
            }.items():
                write(folder / name, value)
            record = {
                "task_id": slot["task_id"],
                "mode": slot["mode"],
                "arm": slot["arm"],
                "index_tier": slot["index_tier"],
                "memory_enabled": slot["memory_enabled"],
                "resolved": passed,
                "harbor_reward_valid": True,
                "generation_cost_usd": cost,
                "generation_cost_source": "claude-code-reported",
                "end_to_end_s": 37.25,
                "harbor_trial": str(folder),
                "model_selected_loom_requests": 1 if slot["mode"] == "natural" else 0,
                "loom_physical_requests": 3 if slot["mode"] == "natural" else 0,
            }
            self.entries.append({"order": order, "result": record})
            self.raw.append(raw)
            self.locks.append(lock)
        self.sync_job()

    def test_study_export_generates_pending_reports_before_first_trial(self):
        from examples.software_factory.harbor.study import export

        for slot in self.protocol["schedule"]:
            if slot["arm"].startswith("baseline"):
                slot["mode"] = "baseline"
        self.protocol["schedule_sha256"] = digest(self.protocol["schedule"])
        self.protocol["attempt_budget_usd"] = "0.6"
        (self.source / "result.json").unlink()
        before = hashes(self.source)
        summary = export(self.protocol)
        self.assertEqual(summary["observed"], 0)
        self.assertEqual(summary["attempt_budget_usd"], "0.6")
        self.assertIs(summary["blind_judge"], True)
        self.assertEqual(summary["reporting"]["native_views"]["status"], "awaiting_source_job")
        report = read(self.root / "reports/comparison.json")
        self.assertFalse(report["complete"])
        self.assertEqual(report["primary_arms"]["baseline"]["pending"], 9)
        self.assertTrue((self.root / "reports/charts.html").exists())
        self.assertEqual(hashes(self.source), before)
        self.protocol["judge"] = {"enabled": False}
        self.assertIs(export(self.protocol)["blind_judge"], False)

    def test_historical_primary_keeps_authored_results_separate(self):
        manifest = read(self.root / "historical.json")
        for row in manifest["tasks"]:
            row["scenario_family"] = (
                "historical-issue" if row["task_id"] == self.tasks[0] else "authored"
            )
        write(self.root / "historical.json", manifest)
        self.add(45)
        report = generate_reports(self.protocol, self.entries)
        self.assertEqual(report["primary_cohort"], "historical-issue")
        self.assertFalse(report["pooled_headline"])
        self.assertEqual(report["expected_primary_pair_rows"], 3)
        self.assertEqual(report["primary_arms"]["baseline"]["observed"], 3)
        self.assertEqual(report["cohorts"]["authored"]["arms"]["baseline"]["observed"], 6)
        self.assertEqual(report["all_scenarios_arms"]["baseline"]["observed"], 9)
        self.assertEqual(report["observed_attempts"], 45)

    def test_complete_views_preserve_assets_metrics_and_five_by_nine_pairing(self):
        self.add(45)
        before = hashes(self.source)
        original_entries = copy.deepcopy(self.entries)
        report = generate_reports(self.protocol, self.entries)
        self.assertTrue(report["complete"])
        self.assertEqual(report["scenario_count"], 3)
        self.assertEqual(report["expected_primary_pair_rows"], 9)
        self.assertEqual(report["native_views"]["copied_trials"], 45)
        self.assertFalse(report["charts"]["published"])
        self.assertTrue(Path(report["charts"]["html"]).exists())
        self.assertEqual(report["links"]["charts"], report["charts"]["html"])
        self.assertEqual(read(self.root / "reporting-manifest.json")["charts"], report["charts"])
        for arm, expected in [
            ("baseline", 3),
            ("loom-treesitter", 6),
            ("loom-scip", 5),
            ("loom-treesitter-memory", 7),
            ("loom-scip-memory", 8),
        ]:
            view = self.root / "jobs" / PRIMARY_VIEWS[arm]
            native = read(view / "result.json")
            self.assertEqual(native["n_total_trials"], 9)
            self.assertEqual(native["stats"]["n_completed_trials"], 9)
            self.assertEqual(report["primary_arms"][arm]["resolved"], expected)
            total = {
                "baseline": 0.0876721,
                "loom-treesitter": 0.0875002,
                "loom-scip": 0.0856215,
                "loom-treesitter-memory": 0.09,
                "loom-scip-memory": 0.08,
            }[arm]
            self.assertAlmostEqual(native["stats"]["cost_usd"], total)
            self.assertAlmostEqual(report["primary_arms"][arm]["generation_cost_usd"], total)
        for row in report["paired_rows"]:
            checksums = set()
            for arm in PRIMARY_VIEWS:
                record = row["cells"][arm]
                self.assertIsNotNone(record)
                folder = Path(record["harbor_trial"])
                copied = self.root / "jobs" / PRIMARY_VIEWS[arm] / folder.name
                raw, derived = read(folder / "result.json"), read(copied / "result.json")
                checksums.add(derived["task_checksum"])
                self.assertEqual(
                    {k: v for k, v in derived.items() if k not in {"task_name", "task_checksum"}},
                    {k: v for k, v in raw.items() if k not in {"task_name", "task_checksum"}},
                )
                self.assertEqual(
                    (copied / "agent/trajectory.json").read_bytes(),
                    (folder / "agent/trajectory.json").read_bytes(),
                )
            self.assertEqual(len(checksums), 1)
        self.assertEqual(hashes(self.source), before)
        self.assertEqual(self.entries, original_entries)
        self.assertEqual(len(list((self.root / "reports/attempts").glob("*.json"))), 45)
        self.assertEqual(len(list((self.root / "reports/scenarios").glob("*.json"))), 3)
        self.assertEqual(report["primary_arms"]["baseline"]["mean_native_duration_s"], 36)
        self.assertEqual(report["primary_arms"]["baseline"]["mean_end_to_end_s"], 37.25)
        self.assertEqual(report["primary_arms"]["baseline"]["budget_stopped"], 0)
        self.assertNotIn("budget cap", (self.root / "reports/COMPARISON.md").read_text())

    def test_budget_stops_are_counted_per_arm_and_in_the_comparison_text(self):
        self.add(45)
        # Orders 0 and 5 are no-Loom attempts; order 1 is the first tree-sitter attempt.
        for order, stopped in ((0, True), (5, True), (1, False)):
            self.entries[order]["result"]["budget_stopped"] = stopped
        self.protocol["attempt_budget_usd"] = "0.6"
        report = generate_reports(self.protocol, self.entries)
        self.assertEqual(report["attempt_budget_usd"], "0.6")
        self.assertIs(report["blind_judge"], True)
        self.assertEqual(report["primary_arms"]["baseline"]["budget_stopped"], 2)
        self.assertEqual(report["primary_arms"]["loom-treesitter"]["budget_stopped"], 0)
        comparison = (self.root / "reports/COMPARISON.md").read_text()
        self.assertIn("a per-attempt budget cap of 0.6 USD.", comparison)
        self.assertIn("The per-attempt budget cap ended 2 coding session(s).", comparison)
        pages = self.root / "reports/attempts"
        for page in ("attempt-00.md", "attempt-05.md"):
            self.assertIn("budget cap ended this session", (pages / page).read_text())
        self.assertNotIn("budget cap", (pages / "attempt-01.md").read_text())

    def test_a_three_arm_run_reports_its_arms_alone_and_an_off_judge(self):
        cohort = ("baseline", "loom-scip", "loom-scip-memory")
        self.build(cohort)
        self.protocol["judge"] = {"enabled": False}
        self.add(27)
        report = generate_reports(self.protocol, self.entries)
        self.assertEqual(list(report["primary_arms"]), list(cohort))
        self.assertEqual(report["expected_primary_pair_rows"], 9)
        self.assertEqual(list(report["paired_rows"][0]["cells"]), list(cohort))
        self.assertIs(report["blind_judge"], False)
        self.assertEqual(set(report["native_views"]["views"]), set(cohort))
        self.assertFalse((self.root / "jobs/loom-treesitter").exists())
        self.assertNotIn("treesitter", report["links"]["comparison"])
        comparison = (self.root / "reports/COMPARISON.md").read_text()
        self.assertIn("The blind judge was off: hidden tests alone grade the attempts.", comparison)
        self.assertNotIn("tree-sitter", comparison)
        charts = read(self.root / "reports/charts.json")
        self.assertEqual(list(charts["arms"]), list(cohort))
        self.assertIs(charts["blind_judge"], False)
        self.assertNotIn("judge_fixed", [metric["key"] for metric in charts["metrics"]])

    def test_loom_engagement_is_reported_per_arm_and_per_attempt(self):
        cohort = ("baseline", "loom-scip", "loom-scip-memory")
        self.build(cohort)
        self.add(27)
        context = [
            {
                "event": "PostToolUse",
                "chars": 40,
                "memory_keys": ["flask-memory/project/pitfall/a"],
                "code_paths": ["src/flask/app.py"],
            }
        ]
        for entry in self.entries:
            result = entry["result"]
            loom = result["arm"] != "baseline"
            result.update(
                loom_tool_calls=0,
                loom_hook_chars=40 if result["arm"] == "loom-scip" else 0,
                loom_hook_context=context if result["arm"] == "loom-scip" else [],
                no_loom_use=result["arm"] != "loom-scip",
                failed_treatment=loom and entry["order"] == 2,
            )
        # Attempt 3 left no session transcript.
        next(e for e in self.entries if e["order"] == 3)["result"]["loom_hook_context"] = None
        report = generate_reports(self.protocol, self.entries)
        arms = report["primary_arms"]
        self.assertEqual(arms["loom-scip"]["loom_hook_chars"], 360)
        # The failed treatment is counted, and left out of every total and rate.
        memory = arms["loom-scip-memory"]
        self.assertEqual((memory["observed"], memory["pending"]), (8, 0))
        self.assertEqual((memory["no_loom_use"], memory["failed_treatments"]), (8, 1))
        self.assertIsNone(memory["success_rate"])
        # Its trial sits in a Harbor view of its own, which the comparison does not name:
        # Harbor's comparison and task pages average every trial a view holds.
        views = report["native_views"]["views"]
        arm_view, failed_view = views["loom-scip-memory"], views["failed-treatments"]
        self.assertEqual((arm_view["expected"], arm_view["observed"]), (8, 8))
        self.assertEqual((failed_view["expected"], failed_view["observed"]), (1, 1))
        failed = next(e["result"] for e in self.entries if e["order"] == 2)
        trial = Path(failed["harbor_trial"]).name
        self.assertFalse((self.root / "jobs" / arm_view["job_name"] / trial).exists())
        self.assertTrue((self.root / "jobs" / failed_view["job_name"] / trial).exists())
        counted = [
            e["result"]["generation_cost_usd"]
            for e in self.entries
            if e["result"]["arm"] == "loom-scip-memory" and e["order"] != 2
        ]
        view = read(self.root / "jobs" / arm_view["job_name"] / "result.json")
        self.assertAlmostEqual(view["stats"]["cost_usd"], sum(counted))
        self.assertNotIn(failed_view["job_name"], report["links"]["comparison"])
        self.assertNotIn("cost", report["links"])
        links = read(self.root / "reports/attempts/attempt-02.json")["links"]
        self.assertIn("trajectory", links)
        for key in ("native_job", "trajectory"):
            self.assertIn("/" + failed_view["job_name"] + "/", links[key] + "/")
        self.assertIs(report["complete"], False)
        self.assertIs(read(self.root / "reporting-manifest.json")["evaluation_complete"], False)
        comparison = (self.root / "reports/COMPARISON.md").read_text()
        self.assertIn("27/27 attempts observed across 3 distinct scenarios.", comparison)
        self.assertIn(
            "Failed treatments (no loaded Loom plugin): 1; the arm tables do not count them "
            "as observed.",
            comparison,
        )
        self.assertIn("| Loom + SCIP + historical memory | 8 / 9 |", comparison)
        self.assertIn("## Loom engagement", comparison)
        # The notes on the arm table sit under it, and the scenarios have their own heading.
        self.assertLess(comparison.index("Cost uses"), comparison.index("## Loom engagement"))
        self.assertIn("## Scenarios\n\n- [scenario-a]", comparison)
        self.assertIn("| Loom + SCIP | 0 | 360 | 0 | 0 |", comparison)
        self.assertIn(
            "1 Loom + SCIP + historical memory attempt(s) show no loaded Loom plugin: "
            "failed treatments, not results.",
            comparison,
        )
        self.assertIn(
            "Loom + SCIP + historical memory used no Loom in any attempt, so it says nothing "
            "about Loom, whatever its reward.",
            comparison,
        )
        self.assertNotIn("No Loom used no Loom", comparison)
        pages = self.root / "reports/attempts"
        page = (pages / "attempt-01.md").read_text()
        self.assertIn("### Hook-added Loom context", page)
        self.assertIn(
            "| PostToolUse | 40 | `flask-memory/project/pitfall/a` | `src/flask/app.py` |", page
        )
        self.assertIn("Hook-added Loom context: none.", (pages / "attempt-00.md").read_text())
        self.assertIn(
            "Hook-added Loom context: unknown (no session transcript).",
            (pages / "attempt-03.md").read_text(),
        )
        self.assertIn("a failed treatment, not a result", (pages / "attempt-02.md").read_text())
        charts = read(self.root / "reports/charts.json")
        self.assertIn("loom_hook_chars", [metric["key"] for metric in charts["metrics"]])
        rows = [row for row in charts["attempts"] if row["failed_treatment"]]
        self.assertEqual([(row["order"], row["state"]) for row in rows], [(2, "error")])
        self.assertIn("/jobs/" + failed_view["job_name"] + "/trials/", rows[0]["url"])
        # Every attempt ran, but the failed treatment leaves the run partial, not judging.
        self.assertEqual((charts["complete"], charts["run_status"]), (False, "partial"))

    def test_baseline_first_prompts_are_matched_against_each_loom_arms_task_mean(self):
        self.build(("baseline", "loom-scip", "loom-scip-memory"))
        self.add(27)
        tokens = {"baseline": 20000, "loom-scip": 19000, "loom-scip-memory": 24000}
        for entry in self.entries:
            entry["result"]["first_prompt_input_tokens"] = tokens[entry["result"]["arm"]]
        self.entries[0]["result"]["first_prompt_input_tokens"] = None
        # A failed treatment had no plugin: its shorter prompt is left out of the mean.
        schedule = self.protocol["schedule"]
        failed = next(
            entry
            for entry in self.entries
            if (schedule[entry["order"]]["task_id"], schedule[entry["order"]]["arm"])
            == (schedule[3]["task_id"], "loom-scip-memory")
        )
        failed["result"].update(failed_treatment=True, first_prompt_input_tokens=17000)
        rows = generate_reports(self.protocol, self.entries)["baseline_length_match"]
        self.assertEqual(len(rows), 18)
        by_key = {(row["order"], row["arm"]): row for row in rows}
        self.assertAlmostEqual(by_key[3, "loom-scip"]["difference"], 20000 / 19000 - 1)
        self.assertIs(by_key[3, "loom-scip"]["matched"], True)
        self.assertEqual(
            by_key[3, "loom-scip-memory"]["loom_mean_first_prompt_input_tokens"], 24000
        )
        self.assertIs(by_key[3, "loom-scip-memory"]["matched"], False)
        self.assertIsNone(by_key[0, "loom-scip"]["matched"])
        comparison = (self.root / "reports/COMPARISON.md").read_text()
        self.assertIn("## Baseline length match", comparison)
        self.assertIn("| scenario-a | 15000 | 15100 | +0.7% | 9050 | 2000 |", comparison)
        self.assertIn("so a Loom arm's also counts the Loom server's tools", comparison)
        self.assertIn(
            "| scenario-b | 0 | Loom + SCIP + historical memory | 20000 | 24000 | -16.7% "
            "| unmatched |",
            comparison,
        )
        self.assertIn(
            "| scenario-a | 0 | Loom + SCIP | pending / unknown | 19000 | unknown | unknown |",
            comparison,
        )

    def test_partial_reports_keep_expected_counts_and_null_cells(self):
        self.add(4)
        report = generate_reports(self.protocol, self.entries)
        self.assertFalse(report["complete"])
        self.assertEqual(report["expected_attempts"], 45)
        self.assertEqual(len(report["pending_orders"]), 41)
        self.assertEqual(report["primary_arms"]["baseline"]["pending"], 8)
        self.assertIsNone(report["primary_arms"]["baseline"]["success_rate"])
        self.assertIsNone(report["paired_rows"][1]["cells"]["loom-scip"])
        self.assertEqual(report["attempts"][4]["state"], "pending")
        self.assertIsNone(report["attempts"][4]["metrics"])
        native = read(self.root / "jobs/loom-treesitter/result.json")
        self.assertEqual(native["n_total_trials"], 9)
        self.assertEqual(native["stats"]["n_completed_trials"], 1)
        self.assertEqual(native["stats"]["n_pending_trials"], 8)
        self.assertIsNone(native["finished_at"])

    def test_empty_run_has_pending_reports_without_fake_trials(self):
        report = generate_reports(self.protocol, [])
        self.assertEqual(report["observed_attempts"], 0)
        self.assertIsNone(report["primary_arms"]["baseline"]["generation_cost_usd"])
        self.assertTrue(
            all(cell is None for row in report["paired_rows"] for cell in row["cells"].values())
        )
        native = read(self.root / "jobs/no-loom/result.json")
        self.assertEqual(native["n_total_trials"], 9)
        self.assertEqual(native["stats"]["n_pending_trials"], 9)
        self.assertIsNone(native["stats"]["cost_usd"])

    def test_before_job_creation_reports_pending_and_recreates_missing_markdown(self):
        (self.source / "result.json").unlink()
        report = generate_reports(self.protocol, [])
        self.assertEqual(report["native_views"]["status"], "awaiting_source_job")
        self.assertEqual(report["pending_orders"], list(range(45)))
        attempt = self.root / "reports/attempts/attempt-00.md"
        attempt.unlink()
        generate_reports(self.protocol, [])
        self.assertTrue(attempt.exists())

    def test_late_source_asset_changes_are_detected(self):
        self.add()
        generate_reports(self.protocol, self.entries)
        write(self.source / "trial-00/agent/late.json", {"late": True})
        with self.assertRaisesRegex(PermissionError, "measured trial assets changed"):
            generate_reports(self.protocol, self.entries)

    def test_incremental_export_copies_only_new_trials_and_keeps_asset_permissions(self):
        self.add(3)
        source_asset = self.source / "trial-00/agent/trajectory.json"
        mode = source_asset.stat().st_mode
        first = generate_reports(self.protocol, self.entries)
        self.assertEqual(first["native_views"]["copied_trials"], 3)
        asset = self.root / "jobs/no-loom/trial-00/agent/trajectory.json"
        before = asset.stat().st_mtime_ns
        second = generate_reports(self.protocol, self.entries)
        self.assertEqual(second["native_views"]["copied_trials"], 0)
        self.add()
        third = generate_reports(self.protocol, self.entries)
        self.assertEqual(third["native_views"]["copied_trials"], 1)
        self.assertEqual(asset.stat().st_mtime_ns, before)
        self.assertEqual(source_asset.stat().st_mode, mode)

    def test_cached_asset_mutation_is_detected_without_touching_measured_assets(self):
        self.add()
        generate_reports(self.protocol, self.entries)
        before = hashes(self.source)
        (self.root / "jobs/no-loom/trial-00/agent/trajectory.json").write_text("changed")
        with self.assertRaisesRegex(PermissionError, "asset changed"):
            generate_reports(self.protocol, self.entries)
        self.assertEqual(hashes(self.source), before)

    def test_interrupted_copy_is_recovered_without_a_partial_native_trial(self):
        self.add()
        with patch(
            "examples.software_factory.harbor.reporting.shutil.copytree",
            side_effect=OSError("copy stopped"),
        ):
            with self.assertRaises(OSError):
                generate_reports(self.protocol, self.entries)
        self.assertFalse((self.root / "jobs/no-loom/trial-00").exists())
        recovered = generate_reports(self.protocol, self.entries)
        self.assertEqual(recovered["native_views"]["copied_trials"], 1)
        self.assertTrue((self.root / "jobs/no-loom/trial-00/result.json").exists())

    def test_unknown_cost_and_counters_stay_unknown(self):
        self.add(unknown_cost=True)
        self.entries[0]["result"]["model_selected_loom_requests"] = None
        report = generate_reports(self.protocol, self.entries)
        self.assertIsNone(report["primary_arms"]["baseline"]["generation_cost_usd"])
        self.assertIsNone(report["primary_arms"]["baseline"]["selected_loom_calls"])
        self.assertIsNone(read(self.root / "jobs/no-loom/result.json")["stats"]["cost_usd"])

    def test_central_viewer_root_is_configurable_and_unrelated_jobs_are_refused(self):
        central = self.root.parent / "viewer-jobs"
        self.protocol["reporting"] = {
            "viewer_jobs_root": str(central),
            "viewer_base_url": "http://localhost:9000",
            "job_prefix": "study-",
            "publish_charts": False,
        }
        self.add()
        report = generate_reports(self.protocol, self.entries)
        self.assertTrue((central / "study-no-loom/result.json").exists())
        self.assertTrue(report["links"]["comparison"].startswith("http://localhost:9000/compare?"))
        self.protocol["reporting"]["job_prefix"] = "unrelated-"
        write(central / "unrelated-no-loom/result.json", {"keep": True})
        with self.assertRaisesRegex(PermissionError, "unrelated Harbor job"):
            generate_reports(self.protocol, self.entries)
        self.assertEqual(read(central / "unrelated-no-loom/result.json"), {"keep": True})
