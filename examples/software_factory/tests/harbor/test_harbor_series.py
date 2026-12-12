"""The corrections study runner: plan, bindings, the series loop, spend, stops and reports.

The series tests run `corrections.run` with a scripted Loom (`FakeLoom`) and scripted
trials that write what Harbor and `SeriesClaudeCode` leave in a trial folder, reusing
the recorded two-process stream files; no Docker, no provider and no Harbor job.
"""

import asyncio
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from examples.software_factory.harbor import corrections, launch
from examples.software_factory.harbor import corrections_report as report
from examples.software_factory.harbor.arms import STUDY_ARMS, validate_series_schedule
from examples.software_factory.harbor.billing import ledger_params
from examples.software_factory.harbor.native_environment import mcp_settings, plugin_env
from examples.software_factory.harbor.scopes import binding_for, series_subject
from examples.software_factory.tests.harbor.test_harbor_conventions import LOG_1

ROOT = Path(__file__).resolve().parents[4]
STREAMS = Path(__file__).parent / "fixtures" / "claude-code-two-process"
FIXTURES = Path(__file__).parent / "fixtures" / "corrections"
SESSION = "e76c3d55-edd1-4dbf-aece-9dda90c53089"
FIRST_LINE = "Blueprint names may not contain dots."
TASKS = [f"pallets__flask-{n}" for n in range(4001, 4009)]
PLUGIN_DIR = "/opt/loom-src/integrations/claude-code-plugin"


def write_profile(root: Path, evaluation="demo", tasks=TASKS, conventions=True):
    """A profile with a suite lock and, unless told otherwise, a conventions file."""
    folder = root / "examples/software_factory/evals" / evaluation
    folder.mkdir(parents=True)
    lock = {"tasks": [{"task_id": t, "base_commit": f"{i:040x}"} for i, t in enumerate(tasks)]}
    (folder / "suite.lock.json").write_text(json.dumps(lock))
    if conventions:
        (folder / "conventions.json").write_text(
            json.dumps({"schema": 1, "repository": evaluation, "conventions": [LOG_1]})
        )
    return folder


class FakeMeter:
    def __init__(self, spent=0.0):
        self.spent, self.blocked = spent, False

    def summary(self):
        return {"spent_usd": self.spent, "pending_reserved_usd": 0.0, "complete": True}


class FakeLoom:
    """The Loom calls the runner makes, against in-memory namespaces."""

    def __init__(self, org="corr-abcdef01"):
        self.org = org
        self.namespaces = {}
        self.minted = []
        self.searches = []
        self.unreachable = set()

    def register(self, namespace, *, recording):
        self.namespaces[namespace] = {
            "batches": [],
            "version": "",
            "turns": {},
            "recording": recording,
        }

    def mint(self, name, roles, subject=None):
        self.minted.append((name, roles, subject))
        return "token-" + name

    def call(self, operation, body, token):
        space = self.namespaces[body["namespace"]]
        if operation == "memory.extraction_status":
            pending = sum(b["status"] != "done" for b in space["batches"])
            for batch in space["batches"]:
                batch["status"] = "done"  # the next poll sees the queue drained
            return {"batches": [dict(b) for b in space["batches"]], "pending": pending, "failed": 0}
        if operation == "memory.list":
            return {"total": len(space["batches"]), "namespace_version": space["version"]}
        if operation == "conversation.list":
            rows = space["turns"].get(body["thread_id"], [])
            return {"rows": rows[: body["limit"]], "next_cursor": None}
        if operation == "conversation.search":
            self.searches.append(body)
            thread = body["thread_id"]
            readable = thread not in self.unreachable
            return {
                "hits": [{"thread_id": thread, "ref": f"session:{thread}#1"}] if readable else []
            }
        raise AssertionError(operation)

    def capture(self, namespace, session, started, *, batches=1, turns=None, version="v1"):
        space = self.namespaces[namespace]
        for n in range(batches):
            space["batches"].append(
                {
                    "queue_id": f"q-{session}-{n}-{len(space['batches'])}",
                    "session_id": session,
                    "status": "pending",
                    "written": 2,
                    "enqueued_at": epoch_iso(started + 5 + n),
                }
            )
        if turns:
            space["turns"][session] = turns
        space["version"] = version


def epoch_iso(seconds):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(seconds, UTC).isoformat()


class Study:
    """A frozen corrections protocol over `tasks` × `arms` in a temporary output."""

    def __init__(
        self,
        root: Path,
        *,
        tasks=TASKS[:2],
        arms=("no-loom", "session-memory"),
        repeats=1,
        cap="1000",
    ):
        self.root = root
        self.output = root / "corrections"
        self.output.mkdir(parents=True)
        conventions = root / "conventions.json"
        conventions.write_text(
            json.dumps({"schema": 1, "repository": "flask", "conventions": [LOG_1]})
        )
        schedule = []
        for repeat in range(repeats):
            for index, task in enumerate(tasks, start=1):
                for arm in arms:
                    schedule.append(
                        {
                            "order": len(schedule),
                            "repository": "flask",
                            "repeat": repeat,
                            "task_id": task,
                            "session_index": index,
                            "arm": arm,
                            "series_id": f"flask:{arm}:r{repeat}",
                            **STUDY_ARMS[arm].identity(),
                        }
                    )
        self.protocol = {
            "study": "corrections",
            "run_id": "abcdef0123456789",
            "org": "corr-abcdef01",
            "repository": "flask",
            "launch_output": str(root),
            "output_root": str(self.output),
            "loom_url": "http://loom:7777",
            "server_container": "server",
            "sandbox_policy": str(root / "sandbox.yaml"),
            "solver": {"name": "claude-code", "version": "2.1.326"},
            "solver_model": corrections.SOLVER_MODEL,
            "conventions": {"path": str(conventions), "sha256": "0" * 64},
            "tasks": {
                t: {"base_commit": "a" * 40, "instruction_first_line": FIRST_LINE} for t in tasks
            },
            "schedule": schedule,
            "repeats": repeats,
            "repeats_from": 0,
            "max_spend_usd": cap,
            "per_attempt_high_usd": corrections.PER_ATTEMPT_HIGH_USD,
            "corrections_min_effect": corrections.CORRECTIONS_MIN_EFFECT,
            "relaunch_of": None,
            "qualified_from": None,
            "gold_added": {t: {"src/flask/app.py": ['    print("x")']} for t in tasks},
            "task_dirs": {t: {arm: str(root / "tasks" / t / arm) for arm in arms} for t in tasks},
        }
        (self.output / corrections.QUALIFIED).write_text(
            json.dumps({"kept": ["LOG-1"], "replacement_pairs_qualified": []})
        )
        (root / "launch.json").write_text(json.dumps({"repeats": repeats, "evaluation": "flask"}))
        self.path = self.output / "protocol.json"
        self.path.write_text(json.dumps(self.protocol))
        self.loom = FakeLoom()
        self.meter = FakeMeter()
        self.script = {}  # (order, attempt) -> a trial outcome name
        self.trials = []
        self.ledger_reads = []

    # A scripted trial: what Harbor and the series agent leave in the trial folder.

    async def run_trial(self, protocol, slot, attempt, **_):
        outcome = self.script.get((slot["order"], attempt), "ok")
        folder = self.output / "jobs" / f"{slot['order']:03d}-a{attempt}" / "trial"
        agent = folder / "agent"
        agent.mkdir(parents=True)
        session = f"{SESSION[:-4]}{slot['order']:02d}{attempt:02d}"
        started = 1_000_000.0 + slot["order"] * 1000
        receipt = {
            "task_index": slot["session_index"],
            "plugin": slot["plugin"],
            "streams": ["claude-code.txt"],
            "session_ids": [session],
            "rounds": [{"round": 1, "violations": ["LOG-1"], "diff": "+print(1)\n"}],
            "corrections": ["LOG-1"],
            "final": {"violations": [], "diff": ""},
            "process_started": [started],
            "processes": 1,
            "capture_drain_s": 4.0 if slot["plugin"] else None,
            "step": "done",
            "run_completed": True,
        }
        if outcome == "before_init":
            receipt.update(step="task", run_completed=False, session_ids=[], streams=[])
        elif outcome == "drain_timeout":
            receipt.update(step="drain")
            del receipt["run_completed"]
        if outcome != "before_init":
            stream = (STREAMS / "claude-code.txt").read_text().replace(SESSION, session)
            if slot["plugin"]:
                # The plugin's entry in process 1's system/init row, or none when it did not load.
                init, rest = stream.split("\n", 1)
                row = json.loads(init)
                loaded = outcome != "unloaded"
                row["plugins"] = [{"name": "clickhouse-loom", "path": PLUGIN_DIR}] if loaded else []
                stream = json.dumps(row) + "\n" + rest
            (agent / "claude-code.txt").write_text(stream)
        (agent / corrections.RECEIPT).write_text(json.dumps(receipt))
        raw = {
            "agent_execution": {
                "started_at": epoch_iso(started),
                "finished_at": epoch_iso(started + 300),
            },
            "reward_valid": outcome != "verifier_failed",
            "verifier_result": {"rewards": {"reward": 1}},
        }
        record = corrections.series_fields(slot, raw, folder)
        record["resolved"] = None if record["verifier_failed"] else True
        record["loom_tool_calls"] = 0
        namespace = binding_for(protocol, slot)["memory_namespace"]
        if slot["plugin"] and outcome in ("ok", "verifier_failed", "drain_timeout"):
            self.loom.capture(namespace, session, started, batches=receipt["processes"])
        if slot["plugin"] and outcome == "observation_only":
            self.loom.namespaces[namespace]["version"] = f"v-{slot['order']}"
            record["failure_kind"] = "drain_timeout"
        self.trials.append((slot["order"], attempt, outcome))
        return record

    def loader(self, protocol, binding):
        self.ledger_reads.append(binding)
        events = []
        for session in binding.get("session_ids", []):
            events.append(
                {
                    "org": binding["org"],
                    "namespace": binding["memory_namespace"],
                    "subject": "",
                    "request_id": "",
                    "operation": "worker.extraction_queue",
                    "kind": "worker",
                    "session_id": session,
                    "success": True,
                    "input_tokens": 1000,
                    "output_tokens": 100,
                    "embedding_tokens": 0,
                    "response_tokens": 0,
                    "upstream_cost_usd": 0.02,
                }
            )
        return {"events": events, "memory_rows_written": len(events)}

    def go(self, *, expect_stop=None):
        async def no_sleep(_seconds):
            return None

        coroutine = corrections.run(
            self.path,
            meter=self.meter,
            controller=self.loom,
            run_trial=self.run_trial,
            count_tokens=len,
            loader=self.loader,
            sleep=no_sleep,
            isolate_cache=False,
        )
        if expect_stop:
            with redirect_stdout(io.StringIO()):
                try:
                    asyncio.run(coroutine)
                except corrections.CorrectionsStopped as stopped:
                    return stopped.reason
            raise AssertionError("the run did not stop")
        return asyncio.run(coroutine)

    def journal(self):
        return corrections.Journal(self.output / corrections.JOURNAL).rows()

    def states(self, order):
        return [(r["state"], r["attempt"]) for r in self.journal() if r["order"] == order]

    def ledger(self):
        path = self.root / corrections.LEDGER
        return [json.loads(line) for line in path.read_text().splitlines()]


class Plan(TestCase):
    def test_plan_series_runs_repeat_then_task_then_arm(self):
        rows = corrections.plan_series(TASKS, "flask", 5)
        self.assertEqual(len(rows), 160)
        self.assertEqual(
            [(r["repeat"], r["session_index"], r["arm"]) for r in rows[:5]],
            [
                (0, 1, "no-loom"),
                (0, 1, "session-memory"),
                (0, 1, "recording-only"),
                (0, 1, "both"),
                (0, 2, "no-loom"),
            ],
        )
        self.assertEqual(validate_series_schedule(rows, base_order=TASKS), TASKS)
        swapped = [dict(r) for r in rows]
        swapped[0]["arm"], swapped[1]["arm"] = swapped[1]["arm"], swapped[0]["arm"]
        with self.assertRaises(ValueError):
            validate_series_schedule(swapped, base_order=TASKS)

    def test_relaunch_may_raise_repeats(self):
        rows = corrections.plan_series(TASKS, "flask", 7, repeats_from=1)
        self.assertEqual(sorted({r["repeat"] for r in rows}), [1, 2, 3, 4, 5, 6])
        self.assertEqual(rows[0]["order"], 0)

    def test_corrections_plan_prints_160_attempts_for_five_repeats(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_profile(root)
            args = SimpleNamespace(
                eval="demo", repeats=5, repeats_from=0, qualified_from=None, max_spend_usd="600"
            )
            lines = corrections.plan_lines(root, args)
            self.assertIn("160 series attempts", lines[0])
            self.assertIn("series $576.00, qualification $28.80", lines[2])
            self.assertTrue(lines[-1].startswith("planning figures"))
            args.max_spend_usd = "100"
            lines = corrections.plan_lines(root, args)
        self.assertIn("the launch would stop before its first series attempt", lines[-1])

    def test_prepare_refuses_eval_without_conventions(self):
        line = (
            "evals/{0}/conventions.json not found; the corrections study needs a profile with "
            "conventions (flask has one)"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_profile(root, "bare", conventions=False)
            args = SimpleNamespace(
                eval="bare", repeats=1, repeats_from=0, qualified_from=None, max_spend_usd="300"
            )
            with self.assertRaises(corrections.Refused) as caught:
                corrections.plan_lines(root, args)
            self.assertEqual(str(caught.exception), "corrections plan: " + line.format("bare"))
            with self.assertRaises(corrections.Refused) as caught:
                corrections.prepare(
                    root / "missing.json",
                    root / "out",
                    launch={"evaluation": "bare"},
                    source_root=root,
                    controller_for=None,
                    build_owned_image=None,
                )
            self.assertEqual(str(caught.exception), "prepare: " + line.format("bare"))
            self.assertFalse((root / "out").exists())

            class NoDocker:
                key = "sk-test"

                def run(self, *args, **kwargs):
                    raise AssertionError("Docker ran")

            with self.assertRaises(launch.ConventionsMissing) as caught:
                launch.execute(
                    "run",
                    root / "out-bare",
                    root=root,
                    docker=NoDocker(),
                    evaluation="bare",
                    study="corrections",
                    corrections={"max_spend_usd": "300"},
                )
            self.assertEqual(str(caught.exception), line.format("bare"))
            self.assertFalse((root / "out-bare").exists())
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = launch.main(
                    [
                        "run",
                        "--output",
                        str(root / "out-nosuch"),
                        "--eval",
                        "nosuch",
                        "--study",
                        "corrections",
                        "--max-spend-usd",
                        "300",
                    ]
                )
            self.assertEqual(code, 2)
            self.assertEqual(stderr.getvalue().strip(), "launch: " + line.format("nosuch"))
            self.assertFalse((root / "out-nosuch").exists())

    def test_corrections_cli_imports_without_harbor(self):
        script = (
            "import sys; sys.modules['harbor'] = None\n"
            "from examples.software_factory.harbor import corrections, corrections_report\n"
            "argv = ['plan', '--eval', 'flask', '--repeats', '1', '--max-spend-usd', '300']\n"
            "sys.exit(corrections.main(argv))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, check=False
        )
        self.assertNotIn("ModuleNotFoundError", result.stderr)
        self.assertNotIn(
            "harbor", result.stderr.lower().replace("examples/software_factory/harbor", "")
        )
        self.assertIn(result.returncode, (0, 2))  # flask gets its conventions with its profile


class Bindings(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.study = Study(Path(self.directory.name), arms=tuple(STUDY_ARMS))

    def tearDown(self):
        self.directory.cleanup()

    def slot(self, task_index, arm):
        return next(
            s
            for s in self.study.protocol["schedule"]
            if s["session_index"] == task_index and s["arm"] == arm
        )

    def test_series_binding_same_namespace_across_tasks(self):
        first, second = (binding_for(self.study.protocol, self.slot(i, "both")) for i in (1, 2))
        self.assertEqual(first["memory_namespace"], "corr-flask-both-r0-abcdef01")
        self.assertEqual(first["memory_namespace"], second["memory_namespace"])
        self.assertEqual(first["token_subject"], "sa:series-flask-both-r0")
        self.assertEqual(series_subject(self.slot(2, "both")), first["token_subject"])
        self.assertEqual(
            binding_for(self.study.protocol, self.slot(1, "no-loom"))["memory_namespace"], None
        )
        changed = dict(self.slot(1, "both"), arm="session-memory")
        with self.assertRaises(PermissionError):
            binding_for(self.study.protocol, changed)

    def test_plugin_env_session_memory_off(self):
        env = plugin_env(self.study.protocol, self.slot(1, "recording-only"))
        self.assertEqual(env["LOOM_SESSION_MEMORY"], "off")
        self.assertEqual(env["LOOM_NAMESPACE"], "corr-flask-recording-only-r0-abcdef01")
        self.assertEqual(env["LOOM_API_KEY"], "${LOOM_ATTEMPT_TOKEN_2}")
        for arm in ("session-memory", "both"):
            self.assertNotIn(
                "LOOM_SESSION_MEMORY", plugin_env(self.study.protocol, self.slot(1, arm))
            )
        self.assertEqual(plugin_env(self.study.protocol, self.slot(1, "no-loom")), {})

    def test_plugin_env_leaves_session_end_detached(self):
        for arm in STUDY_ARMS:
            self.assertNotIn(
                "LOOM_SESSION_END_WAIT", plugin_env(self.study.protocol, self.slot(1, arm))
            )

    def test_mcp_settings_empty_for_plugin_arms(self):
        for arm in STUDY_ARMS:
            self.assertEqual(mcp_settings(self.study.protocol, self.slot(1, arm)), "")

    def test_billing_windowed_by_attempt(self):
        binding = binding_for(self.study.protocol, self.slot(1, "both"))
        params = ledger_params({**binding, "attempt_window": [10, 20], "session_ids": ["s1"]})
        self.assertEqual(
            (params["from_s"], params["to_s"], params["session_ids"]), (10, 20, ["s1"])
        )
        self.assertEqual(params["worker"], "worker.extraction_queue")
        self.assertNotIn("session_ids", ledger_params(binding))


class Series(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def test_two_tasks_two_arms_run_through_barrier_billing_journal_and_ledger(self):
        study = Study(self.root)
        summary = study.go()
        self.assertEqual(summary["kept_repeats"], [0])
        self.assertIsNone(summary["stop_reason"])
        self.assertEqual([s for s, _ in study.states(1)], ["started", "completed"])
        completed = [r for r in study.journal() if r["state"] == "completed"]
        self.assertEqual(len(completed), 4)
        loom_rows = [r for r in study.ledger() if r["arm"] == "session-memory"]
        self.assertEqual([r["captured_batches"] for r in loom_rows], [1, 1])
        self.assertEqual(loom_rows[0]["reach"], True)  # the next task reads the session
        self.assertIsNone(loom_rows[1]["reach"])  # the series' last task
        self.assertAlmostEqual(loom_rows[0]["loom_extraction_cost_usd"], 0.02)
        self.assertEqual(loom_rows[0]["loom_extraction_input_tokens"], 1000)
        self.assertEqual([r["repeat_corrections"] for r in loom_rows], [0, 1])
        self.assertEqual(loom_rows[0]["corrections"], 1)
        # The barrier read the series' namespace with one subject for every attempt.
        subjects = {subject for _, roles, subject in study.loom.minted if "series-" in _}
        self.assertEqual(subjects, {"sa:series-flask-session-memory-r0"})
        costs = json.loads((study.output / "provider-costs.json").read_text())
        self.assertEqual(costs["attempts"]["1"]["proof_status"], "known")
        self.assertTrue((study.output / "provider-ledger.json").is_file())
        no_loom = [r for r in study.ledger() if r["arm"] == "no-loom"]
        self.assertEqual([r["loom_provider_cost_usd"] for r in no_loom], [0.0, 0.0])
        self.assertIsNone(no_loom[0]["captured_batches"])

    def test_billing_waits_for_extraction_rows(self):
        # The worker's rows arrive after the first read: the bill waits until two reads agree.
        study = Study(self.root / "late", tasks=TASKS[:1])
        arrived, reads = study.loader, []

        def late(protocol, binding):
            reads.append(binding)
            return arrived(protocol, binding) if len(reads) > 1 else {"events": []}

        study.loader = late
        study.go()
        proof = json.loads((study.output / "provider-costs.json").read_text())["attempts"]["1"]
        self.assertEqual((proof["proof_status"], len(reads)), ("known", 3))
        # Rows that never arrive leave that attempt's billing unknown; the run goes on.
        missing = Study(self.root / "missing", tasks=TASKS[:1])
        missing.loader = lambda protocol, binding: {"events": [], "memory_rows_written": 0}
        with mock.patch.object(corrections, "BILL_TIMEOUT_S", 0):
            missing.go()
        proof = json.loads((missing.output / "provider-costs.json").read_text())["attempts"]["1"]
        self.assertEqual(
            (proof["proof_status"], proof["reason"]), ("unknown", "ExtractionRowsMissing")
        )

    def test_verifier_failure_keeps_completed_attempt(self):
        study = Study(self.root)
        study.script[(0, 1)] = study.script[(1, 1)] = "verifier_failed"
        study.go()
        for order in (0, 1):
            self.assertEqual([s for s, _ in study.states(order)], ["started", "completed"])
        rows = {r["arm"]: r for r in study.ledger() if r["session_index"] == 1}
        for row in rows.values():
            self.assertIsNone(row["resolved"])
            self.assertTrue(row["verifier_failed"])
        self.assertEqual(len([t for t in study.trials if t[0] in (0, 1)]), 2)

    def test_replay_without_capture_runs_in_place(self):
        study = Study(self.root)
        study.script[(1, 1)] = "before_init"
        study.script[(0, 1)] = "before_init"
        study.go()
        self.assertEqual(
            [s for s, _ in study.states(1)], ["started", "infra_failed", "started", "completed"]
        )
        failed = next(
            r for r in study.journal() if r["state"] == "infra_failed" and r["order"] == 1
        )
        self.assertEqual(failed["failure_kind"], "environment")
        row = next(
            r for r in study.ledger() if r["arm"] == "session-memory" and r["session_index"] == 1
        )
        self.assertTrue(row["replayed"])
        self.assertEqual(
            [s for s, _ in study.states(0)], ["started", "infra_failed", "started", "completed"]
        )

    def test_replay_after_captured_failure_breaks_series(self):
        study = Study(self.root)
        study.script[(1, 1)] = "drain_timeout"
        summary = study.go()
        found = next(r for r in study.journal() if r["state"] == "tainted_replay")
        self.assertEqual(len(found["found"]["batches"]), 1)
        self.assertEqual([s for s, _ in study.states(3)], ["withheld"])
        withheld = {w["series_id"]: w["reason"] for w in summary["withheld"]}
        self.assertEqual(withheld, {"flask:session-memory:r0": "tainted_replay"})
        self.assertEqual({r["arm"] for r in study.ledger()}, {"no-loom"})
        self.assertEqual(summary["kept_repeats"], [0])  # a repeat with a withheld series is kept

    def test_observation_row_marks_failed_attempt_tainted(self):
        study = Study(self.root)
        study.script[(1, 1)] = "observation_only"
        study.go()
        found = next(r for r in study.journal() if r["state"] == "tainted_replay")["found"]
        self.assertEqual(found["batches"], [])
        self.assertEqual(found["namespace_version"], ["", "v-1"])

    def test_infra_failure_kind_from_last_step(self):
        agent = self.root / "agent"
        agent.mkdir()
        slot = {"plugin": False}
        for step, kind in (
            ("task", "environment"),
            ("round-1", "resume"),
            ("drain", "drain_timeout"),
        ):
            self.assertEqual(corrections.failure_kind({"step": step}, None, slot, agent), kind)
        self.assertEqual(
            corrections.failure_kind(None, False, {"plugin": True}, agent), "plugin_not_loaded"
        )

    def test_reach_miss_withholds_and_stops(self):
        study = Study(self.root)
        session = f"{SESSION[:-4]}0101"
        study.loom.unreachable.add(session)
        self.assertEqual(study.go(expect_stop=True), "reach")
        summary = json.loads(json.dumps(corrections.export(study.protocol)))
        self.assertEqual(summary["stop_reason"], "reach")
        self.assertEqual(summary["kept_repeats"], [])
        self.assertTrue(all(w["reason"] == "interrupted" for w in summary["withheld"]))

    def test_blocked_gateway_stops_run_not_capture_missing(self):
        study = Study(self.root)
        original = study.run_trial

        async def blocking(protocol, slot, attempt, **kwargs):
            record = await original(protocol, slot, attempt, **kwargs)
            if slot["order"] == 1:
                study.meter.blocked = True  # a timed-out Loom-role call
            return record

        study.run_trial = blocking
        self.assertEqual(study.go(expect_stop=True), "gateway_blocked")
        states = [r["state"] for r in study.journal()]
        self.assertIn("gateway_blocked", states)
        self.assertNotIn("capture_missing", states)
        with redirect_stdout(io.StringIO()) as printed:
            summary = corrections.preserve(self.root, study.meter, loader=study.loader)
        self.assertEqual(summary["stop_reason"], "gateway_blocked")
        self.assertTrue((self.root / corrections.LEDGER).is_file())
        self.assertTrue((study.output / "provider-ledger.json").is_file())
        preservation = json.loads((self.root / "ledger-preservation.json").read_text())
        self.assertEqual(
            preservation["corrections_summary_sha256"],
            hashlib.sha256((self.root / corrections.SUMMARY).read_bytes()).hexdigest(),
        )
        self.assertIn("stopped: gateway_blocked", printed.getvalue())

    def test_spend_cap_counts_solver_and_loom(self):
        # The cap covers the first repeat (4 × $3.60) and the solver's receipts pass it.
        study = Study(self.root, cap="40")
        study.protocol["per_attempt_high_usd"] = 0.5
        study.path.write_text(json.dumps(study.protocol))
        original = study.run_trial

        async def dear(protocol, slot, attempt, **kwargs):
            record = await original(protocol, slot, attempt, **kwargs)
            record["generation_cost_usd"] = 15.0
            return record

        study.run_trial = dear
        self.assertEqual(study.go(expect_stop=True), "spend_cap")
        self.assertEqual(len(study.trials), 3)  # $45 of receipts stop the fourth attempt
        rows = [{"state": "completed", "generation_cost_usd": None}]
        meter = FakeMeter(spent=1.25)
        self.assertEqual(
            corrections.observed_spend(meter, rows, per_attempt_high_usd=3.6), 1.25 + 3.6
        )

    def test_spend_cap_checks_whole_repeat(self):
        study = Study(self.root, cap="72")  # 20 attempts at the high figure, a repeat needs 32
        self.assertEqual(study.go(expect_stop=True), "spend_cap")
        self.assertEqual(study.trials, [])

    def test_plugin_missing_is_infra_failure(self):
        study = Study(self.root)
        study.script[(1, 1)] = study.script[(1, 2)] = "unloaded"
        self.assertEqual(study.go(expect_stop=True), "plugin_not_loaded")
        failed = [r for r in study.journal() if r["state"] == "infra_failed"]
        self.assertEqual([r["failure_kind"] for r in failed], ["plugin_not_loaded"] * 2)
        self.assertNotIn("capture_missing", [r["state"] for r in study.journal()])


class Stops(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def test_export_withholds_partly_complete_repeat_and_prints_relaunch(self):
        study = Study(self.root, repeats=2, cap="1000")
        study.protocol["max_spend_usd"] = "1000"
        study.path.write_text(json.dumps(study.protocol))
        (self.root / "launch.json").write_text(json.dumps({"repeats": 2, "evaluation": "flask"}))
        original = study.run_trial

        async def interrupt(protocol, slot, attempt, **kwargs):
            if (
                slot["repeat"] == 1
                and slot["session_index"] == 2
                and slot["arm"] == "session-memory"
            ):
                raise KeyboardInterrupt
            return await original(protocol, slot, attempt, **kwargs)

        study.run_trial = interrupt
        with self.assertRaises(KeyboardInterrupt):
            study.go()
        with redirect_stdout(io.StringIO()) as printed:
            summary = corrections.preserve(self.root, study.meter, loader=study.loader)
        self.assertEqual(summary["kept_repeats"], [0])
        self.assertEqual(summary["next_repeat"], 1)
        repeat_one = [w for w in summary["withheld"] if w["series_id"].endswith(":r1")]
        self.assertEqual({w["reason"] for w in repeat_one}, {"interrupted"})
        self.assertEqual(len(repeat_one), 2)
        self.assertEqual({r["repeat"] for r in study.ledger()}, {0})
        command = summary["relaunch_command"]
        self.assertIn("--repeats 2 --repeats-from 1", command)
        self.assertIn(f"--qualified-from {self.root} ", command)
        self.assertIn(f"--output {self.root}-r1", command)
        self.assertIn("--max-spend-usd 120", command)  # one repeat at $3.60 × 32, rounded up
        self.assertIn("stopped: interrupted; kept repeats 0–0, next repeat 1", printed.getvalue())
        self.assertIn("relaunch with: " + command, printed.getvalue())

    def test_relaunch_refuses_overlapping_repeat(self):
        earlier = self.root / "earlier"
        (earlier / "corrections").mkdir(parents=True)
        (earlier / "corrections" / corrections.QUALIFIED).write_text("{}")
        summary = json.dumps({"next_repeat": 1, "run_id": "r" * 32})
        (earlier / corrections.SUMMARY).write_text(summary)
        digest = hashlib.sha256(summary.encode()).hexdigest()
        (earlier / "ledger-preservation.json").write_text(
            json.dumps({"corrections_summary_sha256": digest})
        )
        self.assertEqual(corrections.earlier_launch(earlier, 1)["next_repeat"], 1)
        for wrong in (0, 2):
            with self.assertRaises(corrections.Refused) as caught:
                corrections.earlier_launch(earlier, wrong)
            self.assertIn("--repeats-from must be 1", str(caught.exception))
        (earlier / "ledger-preservation.json").write_text(
            json.dumps({"corrections_summary_sha256": "0" * 64})
        )
        with self.assertRaises(corrections.Refused):
            corrections.earlier_launch(earlier, 1)
        shutil.rmtree(earlier / "corrections")
        with self.assertRaisesRegex(corrections.Refused, "stopped before qualification finished"):
            corrections.earlier_launch(earlier, 1)

    def test_relaunch_command_suggests_repeats_after_a_pilot(self):
        failures = {arm: {"attempts": 8, "failed": 0} for arm in STUDY_ARMS}
        summary = {"stop_reason": None, "next_repeat": 1, "failures": failures}
        command = corrections.relaunch_command(
            summary, {"repeats": 1, "evaluation": "flask"}, Path("/out")
        )
        self.assertIn("--repeats 5 --repeats-from 1", command)
        failures["both"]["failed"] = 3  # a pooled rate of 1 in 8
        command = corrections.relaunch_command(
            summary, {"repeats": 1, "evaluation": "flask"}, Path("/out")
        )
        self.assertIn("--repeats 15 --repeats-from 1", command)
        done = {"stop_reason": None, "next_repeat": 5, "failures": failures}
        self.assertIsNone(
            corrections.relaunch_command(done, {"repeats": 5, "evaluation": "flask"}, Path("/o"))
        )

    def test_corrections_launch_records_max_spend(self):
        options = launch.corrections_options({"max_spend_usd": "300", "repeats": 1}, None, None)
        self.assertEqual(
            options,
            {"max_spend_usd": "300", "repeats": 1, "repeats_from": 0, "qualified_from": None},
        )
        with self.assertRaisesRegex(launch.LaunchError, "--max-spend-usd"):
            launch.corrections_options({}, None, None)
        with self.assertRaisesRegex(launch.LaunchError, "both --repeats-from and --qualified-from"):
            launch.corrections_options(
                {"max_spend_usd": "1", "repeats": 3, "repeats_from": 1}, None, None
            )
        output = self.root / "out"
        output.mkdir()
        (output / "launch.json").write_text(
            json.dumps(
                {
                    "kind": "loom-factory-launch",
                    "study": "corrections",
                    "budget_usd": None,
                    "max_spend_usd": "300",
                    "pilot_task": None,
                    "loom_schema_profile": "standard",
                }
            )
        )
        (output / corrections.SUMMARY).write_text(
            json.dumps(
                {
                    "stop_reason": "spend_cap",
                    "kept_repeats": [0],
                    "next_repeat": 1,
                    "relaunch_command": "R",
                }
            )
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = launch._execute(
                "resume",
                output,
                None,
                root=ROOT,
                docker=None,
                descriptor={"id": "flask"},
                pilot_task=None,
                pilot_repeats=1,
                loom_schema_profile=None,
                workspace_manifest_path=None,
                disable_prompt_caching=False,
            )
        self.assertEqual(code, 2)
        self.assertIn("relaunch with: R", stderr.getvalue())


class Transcript(TestCase):
    def test_injected_tokens_from_hook_attachments(self):
        rows = report.json_lines(FIXTURES / "session.jsonl")
        texts = report.hook_texts(rows)
        self.assertEqual([event for event, _ in texts], ["SessionStart", "UserPromptSubmit"])
        self.assertEqual(report.loom_hook_turns(rows), 1)
        items = report.attention_items(texts)
        self.assertEqual(
            [item["line"] for item in items],
            [
                "- 3 memories in corr-flask-both-r0 conflict about the release script; resolve "
                "them at https://loom.example/review/7",
                "Also waiting: 2 memories to review",
            ],
        )

    def test_loom_relayed_questions_match_attention_items(self):
        items = report.attention_items(
            report.hook_texts(report.json_lines(FIXTURES / "session.jsonl"))
        )
        message = (
            "Done. Separately, 3 memories conflict about the release script: should I resolve them?"
        )
        self.assertTrue(report.relays(message, items))
        self.assertTrue(report.relays("Done. Want me to look at the memories to review?", items))
        self.assertFalse(
            report.relays("Done. 3 memories conflict about the release script.", items)
        )
        self.assertFalse(report.relays("Done. Should I also add a test?", items))

    def test_cost_sums_every_process(self):
        usage = corrections.process_usage(STREAMS, ["claude-code.txt", "claude-code-r1.txt"])
        self.assertAlmostEqual(usage["generation_cost_usd"], 0.0203025)
        self.assertEqual(usage["process_costs_usd"], [0.010085, 0.010217])
        self.assertEqual(usage["model_output_tokens"], 42 + 48)
        self.assertEqual(usage["model_uncached_input_tokens"], 222 + 228)
        self.assertIsNone(
            corrections.process_usage(STREAMS, ["claude-code.txt", "nope.txt"])[
                "generation_cost_usd"
            ]
        )

    def test_recording_arm_lost_correction_round_is_capture_missing(self):
        turns = [
            {
                "msg_id": str(i),
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"{FIRST_LINE} {i}" if i == 0 else "ok",
                "ts": i,
            }
            for i in range(60)
        ]
        self.assertTrue(corrections.recording_proof(turns, FIRST_LINE, 1))
        self.assertFalse(corrections.recording_proof(turns, FIRST_LINE, 2))
        turns.append(
            {
                "msg_id": "c",
                "role": "user",
                "content": corrections.CORRECTION_HEADER + "\n- x",
                "ts": 61,
            }
        )
        self.assertFalse(corrections.recording_proof(turns, FIRST_LINE, 2))  # no reply after it
        turns.append({"msg_id": "r", "role": "assistant", "content": "fixed", "ts": 62})
        self.assertTrue(corrections.recording_proof(turns, FIRST_LINE, 2))


class Reports(TestCase):
    def test_summary_counts_failures_by_kind(self):
        rows = [
            {"arm": "both", "state": "completed", "attempt": 1, "verifier_failed": True},
            {"arm": "both", "state": "infra_failed", "attempt": 1, "failure_kind": "drain_timeout"},
            {"arm": "both", "state": "tainted_replay", "attempt": 1},
            {"arm": "both", "state": "completed", "attempt": 1},
            {
                "arm": "no-loom",
                "state": "infra_failed",
                "attempt": 1,
                "failure_kind": "environment",
            },
            {"arm": "no-loom", "state": "completed", "attempt": 2},
        ]
        counts = report.failure_counts(rows)
        both = counts["both"]
        self.assertEqual((both["attempts"], both["failed"], both["verifier_failed"]), (3, 1, 1))
        self.assertEqual(both["by_kind"], {"drain_timeout": 1})
        self.assertAlmostEqual(both["projected_series_withheld"], 1 - (2 / 3) ** 8)
        self.assertAlmostEqual(counts["no-loom"]["projected_series_withheld"], 1 - (1 - 0.25) ** 8)
        self.assertEqual(counts["no-loom"]["replayed_in_place"], 1)

    def test_corrections_report_text_matches_layout(self):
        outputs = [FIXTURES / "one-repository" / name for name in ("launch-a", "launch-b")]
        golden = (FIXTURES / "one-repository.txt").read_text()
        self.assertEqual(report.report_text(outputs), golden)

    def test_corrections_report_two_repositories_layout(self):
        outputs = [FIXTURES / "two-repositories" / name for name in ("flask", "second")]
        golden = (FIXTURES / "two-repositories.txt").read_text()
        self.assertEqual(report.report_text(outputs), golden)


class Runtime(TestCase):
    def test_corrections_runtime_runs_extraction_queue(self):
        from unittest import mock

        from examples.software_factory.harbor import native_setup

        settings = SimpleNamespace(extraction_queue_interval_seconds=15)
        with (
            mock.patch.object(native_setup.subprocess, "Popen") as popen,
            mock.patch("builtins.open", mock.mock_open()),
            mock.patch.dict(sys.modules, {"server.settings": SimpleNamespace(settings=settings)}),
        ):
            popen.return_value.pid = 7
            receipt = native_setup.external(
                {"operation": "start_memory_worker", "body": {"extraction_queue": True}}
            )
            primary = native_setup.external({"operation": "start_memory_worker", "body": {}})
        command = popen.call_args_list[0].args[0]
        self.assertEqual(command[-2:], ["--memory-loop", "--extraction-queue"])
        self.assertEqual(
            receipt["extraction_queue"],
            {
                "module": "server.memory.workers.extraction_queue",
                "function": "run_pass",
                "interval_s": 15,
            },
        )
        self.assertEqual(popen.call_args_list[1].args[0][-1], "--memory-loop")
        self.assertNotIn("extraction_queue", primary)

    def test_corrections_memory_loop_starts_event_emitter(self):
        from unittest import mock

        from examples.software_factory.harbor import native_setup

        events = []

        class Stop(Exception):
            pass

        class Emitter:
            async def start(self):
                events.append("emitter started")

            async def stop(self):
                events.append("emitter stopped")

        class Client:
            async def connect(self):
                events.append("connected")

            async def disconnect(self):
                events.append("disconnected")

        async def code_links():
            events.append("code links")
            raise Stop

        async def extraction_queue():
            events.append("extraction queue")

        settings = SimpleNamespace(
            memory_code_links_interval_seconds=0, extraction_queue_interval_seconds=0
        )
        modules = {
            "server.core.ch": SimpleNamespace(get_client=Client, set_query_tag=events.append),
            "server.observability": SimpleNamespace(get_emitter=lambda: emitter),
            "server.memory.workers.code_links": SimpleNamespace(run_pass=code_links),
            "server.memory.workers.extraction_queue": SimpleNamespace(run_pass=extraction_queue),
            "server.settings": SimpleNamespace(settings=settings),
        }
        emitter = Emitter()
        with mock.patch.dict(sys.modules, modules), self.assertRaises(ExceptionGroup):
            asyncio.run(native_setup.memory_loop(extraction_queue=True))
        self.assertEqual(events[:2], ["connected", "emitter started"])
        self.assertIn("bench.factory.native_extraction_queue", events)
        self.assertIn("extraction queue", events)
        self.assertEqual(events[-2:], ["emitter stopped", "disconnected"])

    def test_corrections_runtime_pins_every_model_role(self):
        from bench.models_used import llm_roles
        from examples.software_factory.harbor.provision import pinned_roles
        from server.settings.catalog import ModelSettings

        pinned = pinned_roles("claude-sonnet-5-5")
        fields = ModelSettings.model_fields
        expected = {
            role
            for role in llm_roles(("assistant_",))
            if fields[role].default and fields[role].default != "claude-sonnet-5-5"
        }
        self.assertEqual(set(pinned), expected)
        self.assertTrue(expected)
        self.assertEqual(set(pinned.values()), {"claude-sonnet-5-5"})
        self.assertFalse(any(role.startswith("assistant_") for role in pinned))
