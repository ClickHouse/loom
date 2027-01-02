"""Each attempt reports what the Loom plugin's hooks added to its session, with the memory
keys and code paths they named; a Loom attempt whose session shows no loaded plugin is a
failed treatment, which ends the live run."""

import asyncio
import csv
import io
import json
import shutil
import sys
import tempfile
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from examples.software_factory.factory.model import digest
from examples.software_factory.harbor import one_shot, study
from examples.software_factory.harbor.engagement import (
    code_paths,
    engagement,
    injected_text,
    memory_keys,
)
from examples.software_factory.harbor.native_metrics import measurements
from examples.software_factory.harbor.paired import analyze
from examples.software_factory.tests.harbor.test_paired import inputs
from examples.software_factory.tests.harbor.test_spend_cap import OWNER, FakeJob

# Transcript rows holding text the plugin's own renderers print (generate.mjs).
FIXTURE = Path(__file__).parent / "fixtures/loom-engagement/session.jsonl"
KEY = "flask-memory/project/decision/json-provider"


def attachment(value, **extra):
    return {"type": "attachment", "attachment": value, **extra}


def trial_with(folder: Path, *transcripts: Path | list[dict]) -> Path:
    """A trial folder whose agent kept `transcripts` as Harbor keeps Claude Code's."""
    projects = folder / "agent/sessions/projects/-workspace"
    projects.mkdir(parents=True)
    for number, transcript in enumerate(transcripts):
        path = projects / (f"subagents/agent-{number}.jsonl" if number else "session.jsonl")
        path.parent.mkdir(exist_ok=True)
        if isinstance(transcript, Path):
            shutil.copy(transcript, path)
        else:
            path.write_text("".join(json.dumps(row) + "\n" for row in transcript))
    return folder


class HookContext(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_each_hook_event_the_plugin_renders_is_counted_with_what_it_named(self):
        found = engagement(trial_with(self.folder, FIXTURE), 0)
        rows = [json.loads(line) for line in FIXTURE.read_text().splitlines()]
        texts = [injected_text(row) for row in rows]
        self.assertEqual(
            [(item["event"], item["chars"]) for item in found["loom_hook_context"]],
            [
                (event, len(text))
                for event, text in zip(
                    ("SessionStart", "UserPromptSubmit", "PostToolUse", "PreToolUse"),
                    texts,
                    strict=False,
                )
            ],
        )
        self.assertEqual(texts[4:], [None, None])
        self.assertEqual(
            [(item["memory_keys"], item["code_paths"]) for item in found["loom_hook_context"]],
            [
                # The primer: its code bundle and its memory pack, less a turn and a guide.
                ([KEY], ["src/flask/app.py", "src/flask/json/provider.py"]),
                ([KEY], []),
                (
                    ["flask-memory/project/pitfall/url rules"],
                    ["src/flask/app.py", "tests/test_basic.py"],
                ),
                ([], ["src/flask/helpers.py"]),
            ],
        )
        self.assertEqual(found["loom_hook_injections"], 4)
        self.assertEqual(found["loom_hook_chars"], sum(len(text) for text in texts[:4]))
        self.assertEqual(
            found["loom_hook_by_event"],
            {
                event: {"injections": 1, "chars": len(text)}
                for event, text in zip(
                    ("SessionStart", "UserPromptSubmit", "PostToolUse", "PreToolUse"),
                    texts,
                    strict=False,
                )
            },
        )
        self.assertEqual(
            found["loom_hook_memory_keys"], [KEY, "flask-memory/project/pitfall/url rules"]
        )
        self.assertIs(found["no_loom_use"], False)

    def test_json_context_on_any_event_and_plain_output_at_session_and_prompt_start(self):
        # The row shapes Claude Code 2.1.326 recorded in a network-less run of a stub plugin:
        # plain output carries the reminder it rendered at SessionStart and UserPromptSubmit,
        # and none at a tool hook. JSON output, at SessionStart too, leaves its hook_success
        # row empty and unrendered and puts the context in a hook_additional_context row,
        # so it counts once.
        def plain(event, rendered):
            value = {
                "type": "hook_success",
                "hookEvent": event,
                "content": "ctx",
                "stdout": "ctx\n",
            }
            return attachment(value, rendered=rendered)

        shown = "<system-reminder>\nSessionStart:startup hook success: ctx\n</system-reminder>"
        reminder = [{"content": shown}]
        json_output = {
            "type": "hook_success",
            "hookEvent": "SessionStart",
            "content": "",
            "stdout": json.dumps({"hookSpecificOutput": {"additionalContext": "ctx"}}) + "\n",
        }
        for row, text in (
            (attachment(json_output), None),
            (
                attachment(
                    {
                        "type": "hook_additional_context",
                        "hookEvent": "SessionStart",
                        "content": ["ctx"],
                    },
                    rendered=[{"content": "SessionStart hook additional context: ctx"}],
                ),
                "ctx",
            ),
            (attachment({"type": "hook_additional_context", "content": ["a", "b"]}), "a\nb"),
            (attachment({"type": "hook_additional_context", "content": "a"}), "a"),
            (attachment({"type": "hook_additional_context", "content": [""]}), None),
            (plain("SessionStart", reminder), "ctx"),
            (plain("UserPromptSubmit", reminder), "ctx"),
            # Plain output of a tool hook never reaches the model: nothing is rendered.
            (plain("PostToolUse", None), None),
            (attachment({"type": "hook_system_message", "content": "shown"}), None),
            (
                attachment({"type": "hook_non_blocking_error", "stderr": "x"}, rendered=reminder),
                None,
            ),
            ({"type": "user", "message": {"content": "- [a/b] typed"}}, None),
            ("not a row", None),
        ):
            with self.subTest(row=row):
                self.assertEqual(injected_text(row), text)

    def test_memory_keys_are_item_labels_of_rows(self):
        text = "\n".join(
            (
                "- [ns/project/decision/a%20b by=human:x date=2021-01-01] one",
                "  - [memory:home/project/fact/c] cited",
                "- [session:s1#4 2021-05-11] a turn",
                "- [guide:ns/3] another namespace's guide",
                "- [guide/3 by=human:x] the namespace's guide",
                "- [knowledge:ns/docs%2Fa.md] a passage",
                "- [profile/profile.render] the profile's stack line",
                "- [knowledge/doc://handbook] a knowledge stack line",
                "- [ch-port] no namespace",
                "- [ ] a checkbox",
                "text - [ns/not/an/item] inside a line",
                "- [ns/project/decision/a%20b] again",
            )
        )
        self.assertEqual(memory_keys(text), ["ns/project/decision/a b", "home/project/fact/c"])

    def test_code_paths_are_files_with_a_directory_and_an_extension(self):
        text = (
            "- [profile/profile.render] an item's label is no file\n"
            "See src/flask/app.py:120, (tests/test_basic.py) and `src/flask/json/provider.py`. "
            "Not https://github.com/pallets/flask/blob/main/src/flask/cli.py, "
            "memory:org/notes.md, a bare setup.py, pallets/flask or src/flask/app.py again."
        )
        self.assertEqual(
            code_paths(text),
            ["src/flask/app.py", "tests/test_basic.py", "src/flask/json/provider.py"],
        )

    def test_subagent_transcripts_count_and_no_transcript_is_unknown(self):
        context = attachment({"type": "hook_additional_context", "content": ["src/a/b.py"]})
        sub = {**context, "attachment": {**context["attachment"], "hookEvent": "PostToolUse"}}
        found = engagement(trial_with(self.folder / "t", [], [sub]), 2)
        self.assertEqual(found["loom_hook_by_event"]["PostToolUse"], {"injections": 1, "chars": 10})
        self.assertEqual(found["loom_hook_code_paths"], ["src/a/b.py"])
        unknown = engagement(self.folder / "none", 0)
        self.assertTrue(all(value is None for value in unknown.values()))

    def test_a_hook_row_naming_no_event_counts_as_unknown_and_the_record_digests(self):
        context = attachment({"type": "hook_additional_context", "content": ["src/a/b.py"]})
        found = engagement(trial_with(self.folder, [context]), 0)
        self.assertEqual(found["loom_hook_by_event"]["unknown"], {"injections": 1, "chars": 10})
        self.assertEqual(list(found["loom_hook_by_event"])[-1], "unknown")
        # The live export digests every result record with its keys sorted.
        self.assertEqual(len(digest(found)), 64)

    def test_no_loom_use_needs_no_tool_call_and_no_hook_context(self):
        empty = trial_with(self.folder / "empty", [])
        with_context = trial_with(self.folder / "context", FIXTURE)
        for trial, calls, expected in (
            (empty, 0, True),
            (empty, 1, False),
            (with_context, 0, False),
            (with_context, None, False),
            (empty, None, None),
            # With no transcript, a Loom tool call still shows Loom use.
            (self.folder / "no-transcript", 2, False),
            (self.folder / "no-transcript", 0, None),
        ):
            with self.subTest(trial=trial.name, calls=calls):
                self.assertIs(engagement(trial, calls)["no_loom_use"], expected)
        self.assertEqual(engagement(empty, 0)["loom_hook_by_event"]["SessionStart"]["chars"], 0)

    def test_measurements_carry_the_attempts_engagement(self):
        trial = trial_with(self.folder / "trial", FIXTURE)
        call = {
            "tool_call_id": "1",
            "function_name": "mcp__plugin_clickhouse-loom_loom__loom_code_grep",
        }
        (trial / "agent/trajectory.json").write_text(
            json.dumps(
                {
                    "agent": {"name": "claude-code"},
                    "steps": [{"tool_calls": [call]}],
                    "final_metrics": {},
                }
            )
        )
        measured = measurements({}, trial)
        self.assertEqual(measured["loom_tool_calls"], 1)
        self.assertEqual(measured["loom_hook_injections"], 4)
        self.assertIs(measured["no_loom_use"], False)


class FailedTreatment(TestCase):
    def record(self, mode, loaded, agent="claude-code"):
        slot = {
            "order": 0,
            "task_id": "t",
            "mode": mode,
            "arm": "baseline" if mode == "baseline" else "loom-scip",
            "index_tier": None if mode == "baseline" else "scip",
            "memory_enabled": False,
            "repeat": 0,
        }
        raw = {
            "agent_info": {"name": agent},
            "started_at": "2000-01-01T00:00:00+00:00",
            "finished_at": "2000-01-01T00:00:01+00:00",
            "reward_valid": True,
            "verifier_result": {"rewards": {"reward": 1}},
        }
        observed = {"loom_plugin_loaded": loaded, "loom_tool_calls": 0}
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(study, "measurements", return_value=observed):
            return study.result_record(slot, raw, folder, task_kind="k", model_id="m")

    def test_a_loom_attempt_without_the_plugin_is_a_failed_treatment(self):
        for mode, loaded, agent, failed in (
            ("natural", True, "claude-code", False),
            ("natural", False, "claude-code", True),
            # Unknown is not loaded: the attempt shows no treatment.
            ("natural", None, "claude-code", True),
            ("baseline", False, "claude-code", False),
            ("natural", None, "oracle", False),
        ):
            with self.subTest(mode=mode, loaded=loaded, agent=agent):
                self.assertIs(self.record(mode, loaded, agent)["failed_treatment"], failed)

    def test_any_failed_treatment_so_far_stops_the_run(self):
        miss, hit, base = ("natural", True), ("natural", False), ("baseline", False)
        output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for attempts, stops in (
            ((), False),
            ((hit, base), False),
            ((miss,), True),
            ((hit, base, miss), True),
        ):
            rows = [
                {"order": order, "result": {"mode": mode, "failed_treatment": failed}}
                for order, (mode, failed) in enumerate(attempts)
            ]
            (output / "live-attempts.json").write_text(json.dumps(rows))
            with self.subTest(attempts=attempts):
                if stops:
                    with self.assertRaisesRegex(study.TreatmentFailed, study.TREATMENT_STOP):
                        study.check_treatment(output)
                else:
                    study.check_treatment(output)

    def test_main_reports_a_treatment_stop_inside_harbor_groups_as_a_stop(self):
        argv = ["one_shot", "run", "--output", "o", "--source-root", "s", "--owner", OWNER]
        argv += ["--eval", "flask"]
        stop = study.TreatmentFailed(study.TREATMENT_STOP)
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(
                one_shot,
                "execute",
                side_effect=ExceptionGroup("job", [ExceptionGroup("t", [stop])]),
            ),
            mock.patch.object(one_shot.signal, "signal"),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exited,
        ):
            one_shot.main()
        self.assertEqual(exited.exception.code, 3)
        self.assertEqual(
            json.loads(stderr.getvalue()), {"state": "stopped", "reason": study.TREATMENT_STOP}
        )


class LiveTreatmentStop(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = root / "study"
        self.output.mkdir()
        self.trials = root / "trials"
        self.wait = mock.AsyncMock()
        self.audit = mock.Mock()

    def run_job(self, attempts, *, cache=False, spend_check=lambda: None):
        """A live job over `attempts` of (mode, failed treatment); the export lists the
        attempts whose intent the start hook wrote, as the real export would."""
        protocol = {
            "output_root": str(self.output),
            "schedule": [
                {"arm": "baseline" if mode == "baseline" else "loom-scip"} for mode, _ in attempts
            ],
            "server_container": "c" * 64,
        }
        if cache:
            protocol["prompt_cache_isolation"] = "provider-expiry-between-attempts"
        path = self.output / "protocol.json"
        path.write_text(json.dumps(protocol))
        for name in ("live-job.json", "index-content.json"):
            (self.output / name).write_text("{}")
        (self.output / "live-attempts.json").write_text("[]")
        tasks = [SimpleNamespace(path=Path(f"slot-{order:02d}")) for order in range(len(attempts))]
        config = SimpleNamespace(
            n_concurrent_trials=1, retry=SimpleNamespace(max_retries=0), tasks=tasks
        )

        def export(protocol, kind="live"):
            done = sorted(int(p.stem[-2:]) for p in self.output.glob("live-intent-*.json"))
            rows = [
                {
                    "order": order,
                    "result": {"mode": attempts[order][0], "failed_treatment": attempts[order][1]},
                }
                for order in done
            ]
            (self.output / "live-attempts.json").write_text(json.dumps(rows))
            return {"fairness_verified": True}

        harbor = "examples.software_factory.harbor"
        with (
            mock.patch.object(study, "verify"),
            mock.patch.object(study, "verify_qualifications"),
            mock.patch.object(study, "load_credentials"),
            mock.patch.object(study, "JobConfig", SimpleNamespace(model_validate=lambda _: config)),
            mock.patch.object(
                study,
                "Job",
                SimpleNamespace(create=mock.AsyncMock(return_value=FakeJob(config, self.trials))),
            ),
            mock.patch.object(study, "snapshot", return_value={}),
            mock.patch.object(study, "select_snapshot", return_value={}),
            mock.patch.object(study, "selected_scopes", return_value=[]),
            mock.patch.object(study, "solver_environment", nullcontext),
            mock.patch.object(study, "export", side_effect=export),
            mock.patch.object(study, "audit_provider_costs"),
            mock.patch.object(study, "audit_fairness", self.audit),
            mock.patch.object(study, "run_judging"),
            mock.patch.object(study, "observed_cache_ttl_s", return_value=0),
            mock.patch.object(study, "wait_for_expiry", self.wait),
            mock.patch(harbor + ".native_trace.summarize", return_value={}),
            mock.patch(harbor + ".native_metrics.capture_turn_usage"),
            mock.patch(harbor + ".trace_capture.capture_or_report"),
            redirect_stdout(io.StringIO()),
        ):
            return asyncio.run(study.run(path, "live", spend_check=spend_check))

    def intents(self):
        return len(list(self.output.glob("live-intent-*.json")))

    def test_the_run_stops_before_the_attempt_after_a_failed_treatment(self):
        miss, hit, base = ("natural", True), ("natural", False), ("baseline", False)
        with self.assertRaisesRegex(study.TreatmentFailed, study.TREATMENT_STOP):
            self.run_job([hit, base, miss, base])
        self.assertEqual(self.intents(), 3)
        for path in self.output.glob("live-intent-*.json"):
            path.unlink()
        self.run_job([hit, base, hit, base])
        self.assertEqual(self.intents(), 4)

    def test_a_failed_treatment_on_the_last_attempt_stops_before_the_audits(self):
        miss, base = ("natural", True), ("baseline", False)
        with self.assertRaisesRegex(study.TreatmentFailed, study.TREATMENT_STOP):
            self.run_job([base, miss])
        self.assertEqual(self.intents(), 2)
        self.audit.assert_not_called()

    def test_the_stop_comes_before_the_cache_expiry_wait(self):
        miss = ("natural", True)
        with self.assertRaises(study.TreatmentFailed):
            self.run_job([miss, ("baseline", False)], cache=True)
        # The one wait is before the first attempt; none follows the failed treatment.
        self.assertEqual(self.wait.await_count, 1)
        self.assertEqual(self.intents(), 1)

    def test_the_treatment_stop_comes_before_the_spend_stop(self):
        def spend_check():
            # The cap refuses every attempt after the first, so only the order decides.
            if json.loads((self.output / "live-attempts.json").read_text()):
                raise one_shot.SpendCapReached("cap")

        for cache in (False, True):
            for path in self.output.glob("live-intent-*.json"):
                path.unlink()
            with self.subTest(cache=cache), self.assertRaises(study.TreatmentFailed):
                self.run_job(
                    [("natural", True), ("baseline", False)], cache=cache, spend_check=spend_check
                )


class EngagementAnalysis(TestCase):
    def test_a_failed_treatment_is_no_result_and_the_cohort_is_incomplete(self):
        order, entries = inputs(("baseline", "loom-scip", "loom-scip-memory"))
        failed = next(e for e in entries if e["result"]["arm"] == "loom-scip")
        failed["result"]["failed_treatment"] = True
        report = analyze(order, entries, resamples=100)
        self.assertFalse(report["complete"])
        self.assertEqual(report["failed_treatment_orders"], [failed["order"]])
        self.assertEqual(report["missing_orders"], [])
        self.assertEqual(report["paired_deltas"], {})
        self.assertIsNone(report["cohort_claude_cost_usd"])
        self.assertEqual(report["arms"]["loom-scip"]["failed_treatments"], 1)
        self.assertEqual(report["arms"]["loom-scip"]["observed"], 8)

    def test_a_loom_arm_with_no_loom_use_in_any_attempt_is_uninformative(self):
        order, entries = inputs(("baseline", "loom-scip", "loom-scip-memory"))
        for entry in entries:
            entry["result"]["no_loom_use"] = entry["result"]["arm"] != "loom-scip-memory"
        entries[-1]["result"]["loom_hook_chars"] = 7
        report = analyze(order, entries, resamples=100)
        arms = report["arms"]
        self.assertTrue(report["complete"])
        self.assertIs(arms["loom-scip"]["uninformative_about_loom"], True)
        self.assertIs(arms["loom-scip-memory"]["uninformative_about_loom"], False)
        # No Loom is the baseline's treatment, not a finding about it.
        self.assertIs(arms["baseline"]["uninformative_about_loom"], False)
        self.assertEqual(arms["loom-scip"]["no_loom_use"], 9)
        entries[0]["result"]["no_loom_use"] = None
        arm = entries[0]["result"]["arm"]
        self.assertEqual(analyze(order, entries, resamples=100)["arms"][arm]["unknown_loom_use"], 1)

    def test_the_summary_and_attempts_table_count_a_failed_treatment_and_total_results(self):
        records = [
            {
                "resolved": False,
                "harbor_reward_valid": True,
                "end_to_end_s": 1,
                "failed_treatment": True,
                "no_loom_use": True,
                "loom_hook_chars": 0,
            },
            {
                "resolved": True,
                "harbor_reward_valid": True,
                "end_to_end_s": 1,
                "failed_treatment": False,
                "no_loom_use": False,
                "loom_hook_chars": 5,
            },
        ]
        summary = study.arm_summary(records)
        self.assertEqual(
            (summary["failed_treatments"], summary["no_loom_use"], summary["loom_hook_chars"]),
            (1, 0, 5),
        )
        self.assertEqual((summary["attempts"], summary["resolved"]), (1, 1))
        schedule = [
            {"order": n, "task_id": "task", "arm": "loom-scip", "repeat": n} for n in (0, 1)
        ]
        entries = [{"order": n, "result": record} for n, record in enumerate(records)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "attempts.csv"
            study.write_attempts(path, {"schedule": schedule}, entries)
            rows = list(csv.DictReader(path.read_text().splitlines()))
        self.assertEqual(
            [(row["failed_treatment"], row["no_loom_use"], row["loom_hook_chars"]) for row in rows],
            [("True", "True", "0"), ("False", "False", "5")],
        )
