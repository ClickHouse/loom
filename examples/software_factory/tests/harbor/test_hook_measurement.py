"""The baseline's neutral CLAUDE.md is public-domain prose cut to what the Loom arms add to
a session's first request, measured against a loopback stand-in for the provider: no
provider credential in the container and one saved main request."""

import ast
import hashlib
import http.server
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from examples.software_factory.harbor import fake_api, hook_measurement, neutral_guidance, study
from examples.software_factory.harbor.hook_measurement import (
    PLACEHOLDER_KEY,
    WORKDIR,
    HookMeasurement,
    first_request,
    public_record,
    request_chars,
)
from examples.software_factory.harbor.native_environment import PLUGIN_SETTINGS
from examples.software_factory.harbor.project_guidance import task_instruction
from examples.software_factory.harbor.public_export import public_metadata

INSTRUCTION = task_instruction("Fix the bug.")
MODEL = "claude-opus-5-5"
LOOM_TOOLS = ({"name": "Bash"}, {"name": "mcp__plugin_clickhouse-loom_loom__loom_code_search"})


def loom_log(
    *,
    plugins=("clickhouse-loom",),
    skills=("loom-code", "loom-memory"),
    server="connected",
    primer=True,
):
    """The start of a Loom session's stream-json output: its SessionStart hook's output,
    then the init row with the plugin's skills, the Loom server and its tools."""
    init = {
        "type": "system",
        "subtype": "init",
        "plugins": [{"name": name} for name in plugins],
        "skills": ["clickhouse-loom:" + name for name in skills],
        "mcp_servers": [{"name": "plugin:clickhouse-loom:loom", "status": server}],
        "tools": [tool["name"] for tool in LOOM_TOOLS],
    }
    start = {"type": "system", "subtype": "hook_response", "hook_event": "SessionStart"}
    start.update(exit_code=0, stdout="Loom primer\n")
    return "".join(json.dumps(row) + "\n" for row in ([start] if primer else []) + [init])


def main_request(system_chars, *, model=MODEL, instruction=INSTRUCTION, tools=({"name": "Bash"},)):
    return {
        "model": model,
        "system": [{"type": "text", "text": "s" * system_chars}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": instruction}]}],
        "tools": list(tools),
    }


class NeutralText(TestCase):
    def test_the_vendored_text_is_the_manifested_public_domain_body(self):
        manifest = json.loads(neutral_guidance.MANIFEST.read_text())
        text = neutral_guidance.source()["text"]
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), manifest["vendored_sha256"])
        self.assertRegex(manifest["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(manifest["notice"], "This document has been placed in the public domain.")
        self.assertTrue(text.isascii())
        # Body prose: no reStructuredText directive, role, literal block or footnote, and
        # no name of a person or a product.
        for pattern in (r"^\.\. ", r"::$", r":pep:", r"\]_", r"\bGuido\b", r"\bCPython\b"):
            self.assertIsNone(re.search(pattern, text, re.MULTILINE), pattern)

    def test_a_changed_or_tool_naming_text_refuses(self):
        with tempfile.TemporaryDirectory() as directory:
            text, manifest = Path(directory) / "text.md", Path(directory) / "source.json"
            for content, message in (
                ("Some prose.\n", "differs from its manifest"),
                ("Ask the Loom hook first.\n", "names Loom"),
            ):
                text.write_text(content)
                sha = hashlib.sha256(
                    b"Other prose.\n" if "differs" in message else content.encode()
                )
                manifest.write_text(json.dumps({"vendored_sha256": sha.hexdigest()}))
                with (
                    self.subTest(message),
                    mock.patch.object(neutral_guidance, "TEXT", text),
                    mock.patch.object(neutral_guidance, "MANIFEST", manifest),
                    self.assertRaisesRegex(PermissionError, message),
                ):
                    neutral_guidance.source()

    def test_a_cut_ends_the_sentence_nearest_the_length(self):
        text = (
            "# Title\n\nOne two three. Four, e.g. five, six. E.g. seven, a.k.a. eight. "
            'Ask "why?" once. Nine?\n\nIn this order:\n\n1. Standard imports.\n\n'
            "# Next\n\nTen eleven."
        )
        ends = neutral_guidance.sentence_ends(text)
        self.assertEqual(
            [text[:end][-5:] for end in ends],
            ["hree.", " six.", "ight.", "once.", "Nine?", "orts.", "even."],
        )
        self.assertEqual(neutral_guidance.cut(text, 30), "# Title\n\nOne two three.\n")
        self.assertEqual(neutral_guidance.cut(text, len(text)), text + "\n")
        for chars in (0, len(text) + 1):
            with self.subTest(chars), self.assertRaisesRegex(PermissionError, "cannot be cut"):
                neutral_guidance.cut(text, chars)
        vendored = neutral_guidance.source()["text"]
        for chars in (500, 5000, 15000):
            with self.subTest(chars):
                cut = neutral_guidance.cut(vendored, chars)
                self.assertTrue(vendored.startswith(cut[:-1]))
                self.assertLess(abs(len(cut) - chars), 400)
                self.assertRegex(cut, r"[.!?][\"')]?\n$")


class FakeApi(TestCase):
    def test_it_saves_the_main_request_unanswered_and_answers_side_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            handler = type(
                "Handler", (fake_api.Handler,), {"folder": folder, "instruction": INSTRUCTION}
            )
            fake_api.count.update(main=0, side=0)
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            base = f"http://127.0.0.1:{server.server_address[1]}"

            # No proxy from the test's environment stands between it and the loopback.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def post(path, body, timeout=5):
                request = urllib.request.Request(base + path, data=json.dumps(body).encode())
                with opener.open(request, timeout=timeout) as response:
                    return response.read().decode()

            side = main_request(10, instruction="Name this session.")
            self.assertEqual(json.loads(post("/v1/messages", side))["content"][0]["text"], "ok")
            self.assertIn("event: message_stop", post("/v1/messages", {**side, "stream": True}))
            self.assertEqual(
                json.loads(post("/v1/messages/count_tokens", side)), {"input_tokens": 1}
            )
            main = main_request(10)
            with self.assertRaises(OSError):
                post("/v1/messages?beta=true", main, timeout=0.5)
            saved = folder / "main-0.json"
            deadline = time.monotonic() + 5
            while not saved.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(json.loads(saved.read_text()), main)
            self.assertEqual((folder / "side-requests").read_text(), "3")
            self.assertEqual(
                fake_api.user_text({"messages": [{"role": "user", "content": "x"}]}), "x"
            )


class RequestSize(TestCase):
    def test_it_counts_the_system_prompt_and_message_text_alone(self):
        body = {
            "system": [{"type": "text", "text": "abc"}, {"type": "text", "text": "de"}],
            "messages": [
                {"role": "user", "content": "fgh"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "ij"},
                        {"type": "image", "source": {"data": "x" * 100}},
                        {"type": "tool_result", "content": "y" * 100},
                    ],
                },
            ],
            "tools": [{"name": "Bash", "description": "z" * 1000}],
        }
        self.assertEqual(request_chars(body), 10)
        self.assertEqual(request_chars({"system": "abcd", "messages": []}), 4)

    def test_only_one_main_request_of_the_solver_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "agent").mkdir()
            (folder / "agent/claude-code.txt").write_text("session output")
            with self.assertRaisesRegex(
                PermissionError, "0 main requests, not one: session output"
            ):
                first_request(folder, INSTRUCTION, MODEL)
            for body in (
                main_request(5, model="claude-haiku-5-5"),
                main_request(5, instruction="Name this session."),
                main_request(5, tools=()),
            ):
                with self.subTest(body), self.assertRaisesRegex(PermissionError, "not the session"):
                    (folder / "main-0.json").write_text(json.dumps(body))
                    first_request(folder, INSTRUCTION, MODEL)
            (folder / "main-0.json").write_text(json.dumps(main_request(5)))
            (folder / "side-requests").write_text("2")
            found = first_request(folder, INSTRUCTION, MODEL)
            self.assertEqual(found["request_chars"], 5 + len(INSTRUCTION))
            self.assertEqual(found["system_chars"], 5)
            self.assertEqual(found["tool_chars"], len('[{"name": "Bash"}]'))
            self.assertEqual(found["side_requests"], 2)
            self.assertIsNone(found["hook_context"])
            transcript = folder / "agent/sessions/projects/-workspace/session.jsonl"
            transcript.parent.mkdir(parents=True)
            row = {
                "type": "attachment",
                "attachment": {
                    "type": "hook_additional_context",
                    "hookEvent": "SessionStart",
                    "content": ["See src/flask/app.py."],
                },
            }
            transcript.write_text(json.dumps(row) + "\n")
            context = first_request(folder, INSTRUCTION, MODEL)["hook_context"]
            self.assertEqual(context[0]["code_paths"], ["src/flask/app.py"])
            (folder / "main-1.json").write_text(json.dumps(main_request(5)))
            with self.assertRaisesRegex(PermissionError, "2 main requests"):
                first_request(folder, INSTRUCTION, MODEL)


class LoomSession(TestCase):
    def test_a_loom_session_shows_the_plugin_skills_primer_and_server_the_audit_needs(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "agent").mkdir()
        (folder / "main-0.json").write_text(json.dumps(main_request(5, tools=LOOM_TOOLS)))
        code, memory = {"memory_enabled": False}, {"memory_enabled": True}
        for log, slot in (
            ("session output\n", code),
            (loom_log(plugins=()), code),
            (loom_log(skills=("loom-code",)), code),
            (loom_log(server="failed"), code),
            (loom_log(primer=False), memory),
        ):
            (folder / "agent/claude-code.txt").write_text(log)
            with (
                self.subTest(log=log, slot=slot),
                self.assertRaisesRegex(PermissionError, "lacks the plugin, a skill"),
            ):
                first_request(folder, INSTRUCTION, MODEL, slot=slot)
        # A code-only arm's primer is not required, as the audit does not require it.
        for log, slot in ((loom_log(primer=False), code), (loom_log(), memory)):
            (folder / "agent/claude-code.txt").write_text(log)
            with self.subTest(log=log, slot=slot):
                loom = first_request(folder, INSTRUCTION, MODEL, slot=slot)
                self.assertEqual(loom["request_chars"], 5 + len(INSTRUCTION))


class Runner:
    """Runs no container: saves the request a session in `image` would send. The common
    image sends 10,000 characters, the Loom arms 14,000 and 16,000 with the Loom server's
    tools, and a baseline the common image's plus its neutral text and a CLAUDE.md
    wrapper."""

    def __init__(self, wrappers):
        self.wrappers, self.calls, self.texts = list(wrappers), [], {}
        # What the memory arm's session shows as it starts.
        self.memory_log = loom_log()

    def build(self, text):
        image = f"sha256:base-{len(self.texts)}"
        self.texts[image] = text
        return image

    def run_measurement(self, image, variables, script, *, network, workdir, folder, timeout):
        self.calls.append({"image": image, "env": variables, "script": script, "network": network})
        tools = LOOM_TOOLS[:1]
        if image == "sha256:comm":
            chars = 10000
        elif image == "sha256:loom":
            memory = "LOOM_NAMESPACE" in variables
            chars, tools = 16000 if memory else 14000, LOOM_TOOLS
            (folder / "agent").mkdir()
            (folder / "agent/claude-code.txt").write_text(self.memory_log if memory else loom_log())
        else:
            chars = 10000 + len(self.texts[image]) + self.wrappers.pop(0)
        body = main_request(
            chars - len(INSTRUCTION), model=variables["ANTHROPIC_MODEL"], tools=tools
        )
        (folder / "main-0.json").write_text(json.dumps(body))


class Measurement(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        tokens = {}
        for name in ("measurement-0", "measurement-1"):
            tokens[name] = self.root / (name + ".token")
            tokens[name].write_text(name + "-token\n")
        arms = ("baseline", "loom-scip", "loom-scip-memory")
        self.plan = {
            "schedule": [
                {
                    "order": order,
                    "task_id": "task",
                    "arm": arm,
                    "mode": "baseline" if arm == "baseline" else "natural",
                    "memory_enabled": arm.endswith("-memory"),
                }
                for order, arm in enumerate(arms * 2)
            ],
            "attempt_scopes": {
                "1": {"org": "org", "memory_namespace": None},
                "2": {"org": "org", "memory_namespace": "memory-2"},
            },
            "measurement_scopes": {
                "task": {
                    "loom-scip": {
                        "org": "org",
                        "memory_namespace": None,
                        "token_file": str(tokens["measurement-0"]),
                    },
                    "loom-scip-memory": {
                        "org": "org",
                        "memory_namespace": "memory-measure-0",
                        "token_file": str(tokens["measurement-1"]),
                    },
                }
            },
            "runtime_network": "owned-network",
        }
        self.agent = study.solver_agent(
            {"solver": {"version": "2.1.326"}, "model_id": MODEL, "attempt_budget_usd": "1.00"},
            disable_prompt_caching=False,
            workspace_ids=(),
        )
        task = SimpleNamespace(problem="Fix the bug.")
        settings = json.dumps({"pluginConfigs": {"clickhouse-loom": {"options": {}}}})

        def attempt_env(plan, slot):
            env = {
                "LOOM_BASE_URL": "http://loom:7777",
                "LOOM_API_KEY": "${LOOM_ATTEMPT_TOKEN_" + str(slot["order"]) + "}",
                "LOOM_ORG": "org",
                "LOOM_AUTO_SIGNUP": "off",
                PLUGIN_SETTINGS: settings,
            }
            if slot["arm"] == "loom-scip-memory":
                env["LOOM_NAMESPACE"] = "memory-" + str(slot["order"])
            return env

        for name, value in (
            ("task_inputs", mock.Mock(return_value=(None, None, task, None))),
            ("attempt_env", attempt_env),
        ):
            patcher = mock.patch.object(hook_measurement, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "provider-key"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def measurement(self, wrappers):
        runner = Runner(wrappers)
        measured = HookMeasurement(
            self.plan, self.agent, Path(tempfile.mkdtemp(dir=self.root)), runner=runner
        )
        return measured, runner

    def match(self, measured, runner):
        return measured.match(
            "task", {"common": "sha256:comm", "loom": "sha256:loom"}, runner.build
        )

    def test_a_loom_session_the_audit_would_refuse_refuses(self):
        for log in (loom_log(plugins=()), loom_log(primer=False)):
            measured, runner = self.measurement([600, 600])
            runner.memory_log = log
            with (
                self.subTest(log=log),
                self.assertRaisesRegex(PermissionError, "lacks the plugin, a skill"),
            ):
                self.match(measured, runner)

    def test_the_baseline_is_cut_to_the_loom_arms_mean_and_recut_once_for_the_wrapper(self):
        measured, runner = self.measurement([600, 600])
        image = self.match(measured, runner)
        self.assertEqual(image, "sha256:base-1")
        record = measured.freeze()["tasks"]["task"]
        self.assertEqual(record["target_request_chars"], 15000)
        self.assertEqual(record["injected_chars"], {"loom-scip": 4000, "loom-scip-memory": 6000})
        text = runner.texts[image]
        self.assertLess(abs(len(text) - 4400), 300)
        self.assertEqual(
            record["baseline"]["neutral_sha256"], hashlib.sha256(text.encode()).hexdigest()
        )
        self.assertEqual(record["baseline"]["builds"], 2)
        self.assertLessEqual(abs(record["difference"]), hook_measurement.TOLERANCE)
        saved = json.loads((measured.output / "hook-measurement.json").read_text())
        self.assertNotIn("text", saved["source"])
        self.assertEqual(
            [call["image"] for call in runner.calls],
            ["sha256:comm", "sha256:loom", "sha256:loom", "sha256:base-0", "sha256:base-1"],
        )
        self.assertEqual(
            [call["network"] for call in runner.calls],
            ["none", "owned-network", "owned-network", "none", "none"],
        )

    def test_no_session_holds_a_provider_credential_and_loom_arms_use_the_measurement_scope(self):
        measured, runner = self.measurement([100])
        self.match(measured, runner)
        self.assertEqual(measured.records["task"]["baseline"]["builds"], 1)
        for call in runner.calls:
            env = call["env"]
            self.assertEqual(env["ANTHROPIC_API_KEY"], PLACEHOLDER_KEY)
            self.assertRegex(env["ANTHROPIC_BASE_URL"], r"^http://127\.0\.0\.1:\d+$")
            self.assertEqual(env["ANTHROPIC_MODEL"], MODEL)
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], WORKDIR + "/agent/sessions")
            self.assertEqual(env["FACTORY_MEASURE_INSTRUCTION"], INSTRUCTION)
            self.assertFalse(any("provider-key" in value for value in env.values()))
            self.assertIn("--max-budget-usd 1.00", call["script"])
        common, code, memory = runner.calls[:3]
        self.assertNotIn("LOOM_API_KEY", common["env"])
        self.assertNotIn("--plugin-dir", common["script"])
        self.assertEqual(code["env"]["LOOM_API_KEY"], "measurement-0-token")
        self.assertNotIn("LOOM_NAMESPACE", code["env"])
        self.assertEqual(memory["env"]["LOOM_API_KEY"], "measurement-1-token")
        self.assertEqual(memory["env"]["LOOM_NAMESPACE"], "memory-measure-0")
        self.assertIn("--plugin-dir", memory["script"])
        self.assertNotIn(PLUGIN_SETTINGS, memory["env"])
        for call in runner.calls:
            checked = subprocess.run(["sh", "-n", "-c", call["script"]], check=False)
            self.assertEqual(checked.returncode, 0)
        # The fake API runs under the image's own Python: the standard library alone.
        tree = ast.parse(hook_measurement.FAKE_API.read_text())
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertFalse(any(isinstance(node, ast.ImportFrom) for node in ast.walk(tree)))
        self.assertEqual(imported, {"http.server", "json", "os", "pathlib", "threading", "time"})

    def test_a_baseline_still_off_after_the_second_cut_refuses(self):
        measured, runner = self.measurement([600, 1200])
        with self.assertRaisesRegex(PermissionError, r"is \+\d\.\d% off the Loom arms' mean"):
            self.match(measured, runner)

    def test_a_measurement_in_an_attempt_namespace_refuses(self):
        scope = self.plan["measurement_scopes"]["task"]["loom-scip-memory"]
        scope["memory_namespace"] = "memory-2"
        measured, runner = self.measurement([100])
        with self.assertRaisesRegex(PermissionError, "an attempt's namespace"):
            self.match(measured, runner)

    def test_the_public_record_names_the_source_and_the_matched_sizes(self):
        measured, runner = self.measurement([100])
        self.match(measured, runner)
        public = public_record(measured.freeze())
        value = {
            "suite": {
                "id": "flask",
                "repository_url": "https://github.com/pallets/flask",
                "languages": ["python"],
                "source_roots": ["src/flask"],
            },
            "model": {"id": MODEL, "provider": "anthropic", "api_version": "2023-06-01"},
            "tasks": [],
            "neutral_guidance": public,
        }
        exported = public_metadata(value)["neutral_guidance"]
        self.assertEqual(exported["source"]["path"], "peps/pep-0008.rst")
        row = exported["tasks"]["task"]
        self.assertEqual(row["target_request_chars"], 15000)
        # The tool definitions are recorded, not sized: the Loom arms' carry the server's.
        self.assertEqual(row["loom_tool_chars"], len(json.dumps(list(LOOM_TOOLS))))
        self.assertEqual(row["baseline_tool_chars"], len(json.dumps(list(LOOM_TOOLS[:1]))))
        self.assertEqual(row["difference"], public["tasks"]["task"]["difference"])
        self.assertEqual(set(row), set(public["tasks"]["task"]))


class StubMeasurement:
    """Sizes nothing: builds the baseline with a fixed text, saves one request and
    freezes a record of the shape `HookMeasurement.freeze` returns."""

    def __init__(self, plan, agent, output, *, runner):
        self.output = output

    def match(self, task_id, images, build_baseline):
        folder = self.output / task_id / "common"
        folder.mkdir(parents=True)
        (folder / "main-0.json").write_text("{}")
        return build_baseline("Neutral prose.\n")

    def freeze(self):
        baseline = {"request_chars": 15100, "tool_chars": 20}
        baseline.update(neutral_chars=15, neutral_sha256="c" * 64)
        record = {
            "source": {"path": "peps/pep-0008.rst"},
            "unit": "characters",
            "tolerance": 0.02,
            "tasks": {
                "task": {
                    "target_request_chars": 15000,
                    "arms": {"loom-scip": {"tool_chars": 90}},
                    "baseline": baseline,
                    "difference": 15100 / 15000 - 1,
                }
            },
        }
        (self.output / "hook-measurement.json").write_text(json.dumps(record))
        return record


class PrepareMeasures(TestCase):
    """`study.prepare` with the image builds and the measurement stubbed."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        files = {name: self.root / name for name in ("index", "history", "evaluation", "refs")}
        files["index"].write_text(json.dumps({"rows": 1}))
        files["history"].write_text("{}")
        files["evaluation"].write_text("{}")
        files["refs"].write_text(json.dumps([{"instance_id": "task", "patch": "diff\n"}]))
        self.previous = self.root / "protocol.json"
        self.previous.write_text(
            json.dumps(
                {
                    "public_reproduction": {"suite": "flask"},
                    "loom_url": "http://loom:7777",
                    "server_container": "server",
                    "runtime_network": "owned-network",
                    "index_content_file": str(files["index"]),
                    "suite": {"source_roots": ["src/flask"]},
                    "tasks": {"task": {"evaluation_file": str(files["evaluation"])}},
                    "schedule": [
                        {"order": 0, "task_id": "task", "arm": "baseline", "mode": "baseline"},
                        {"order": 1, "task_id": "task", "arm": "loom-scip", "mode": "natural"},
                    ],
                    "schedule_sha256": "s" * 64,
                    "model_id": MODEL,
                    "attempt_budget_usd": "1.00",
                    "visible_test_call_limit": None,
                    "historical_manifest": str(files["history"]),
                    "reference_controls_file": str(files["refs"]),
                }
            )
        )
        # The first read matches the frozen snapshot; a test adds the one after measuring.
        self.snapshots = [{"rows": 1}]

        def build_image(folder, dependency, *, project_instructions, build_owned_image, match):
            def build_baseline(text):
                (folder / "neutral-guidance").mkdir()
                (folder / "neutral-guidance/CLAUDE.md").write_text(text)
                return "sha256:base"

            image = {"common": "sha256:comm", "loom": "sha256:loom"}
            image["baseline"] = match(image, build_baseline) if match else image["common"]
            return image

        def stage_task(plan, task_id, output, builder):
            folder = output / "builds" / task_id / "agent"
            folder.mkdir(parents=True)
            image = builder(folder, "sha256:dependency")
            return {"source_sha256": "a" * 64}, {"agent": image, "verifier": "sha256:verifier"}

        task = SimpleNamespace(problem="Fix the bug.")
        self.measurement = mock.Mock(side_effect=StubMeasurement)
        for name, value in (
            ("verified_input_files", mock.Mock(return_value=set())),
            ("verify_catalog", mock.Mock()),
            ("selected_scopes", mock.Mock(return_value=[])),
            ("snapshot", mock.Mock(side_effect=lambda *_: self.snapshots.pop(0))),
            ("load_profile", mock.Mock(return_value=SimpleNamespace(stage_task=stage_task))),
            ("build_image", build_image),
            ("plugin_identity", mock.Mock(return_value={"version": "1", "tree_sha256": "t"})),
            ("task_inputs", mock.Mock(return_value=(None, None, task, None))),
            ("agent_settings", mock.Mock(return_value="")),
            ("env_settings", mock.Mock(return_value="")),
            ("HookMeasurement", self.measurement),
        ):
            patcher = mock.patch.object(study, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def prepare(self, runner, **options):
        output = self.root / "study"
        return study.read(
            study.prepare(
                self.previous,
                output,
                build_owned_image=None,
                measurement_runner=runner,
                **options,
            )
        ), output

    def test_the_measurement_is_frozen_published_and_hashed(self):
        self.snapshots.append({"rows": 1})
        runner = object()
        protocol, output = self.prepare(runner=runner, workspace_ids=("wrkspc_a", "wrkspc_b"))
        # The measurement gets the runner it was given and, unlike the live attempts with
        # their workspaces, a session with no key template.
        (_, agent, _), options = self.measurement.call_args
        self.assertIs(options["runner"], runner)
        self.assertNotIn("${", json.dumps(agent["env"]))
        record = protocol["neutral_guidance"]
        self.assertEqual(record["tasks"]["task"]["target_request_chars"], 15000)
        public = protocol["public_reproduction"]["neutral_guidance"]
        self.assertEqual(public, public_record(record))
        self.assertEqual(protocol["harbor_images"]["task"]["agent"]["baseline"], "sha256:base")
        for path in (
            "hook-measurement/hook-measurement.json",
            "hook-measurement/task/common/main-0.json",
            "builds/task/agent/neutral-guidance/CLAUDE.md",
        ):
            self.assertIn(str(output / path), protocol["files"])

    def test_an_index_the_measurement_changed_refuses(self):
        self.snapshots.append({"rows": 2})
        with self.assertRaisesRegex(PermissionError, "measurement changed the source index"):
            self.prepare(runner=object())

    def test_without_a_runner_the_baseline_is_the_common_image(self):
        protocol, _ = self.prepare(runner=None)
        self.assertNotIn("neutral_guidance", protocol)
        self.assertEqual(protocol["harbor_images"]["task"]["agent"]["baseline"], "sha256:comm")
