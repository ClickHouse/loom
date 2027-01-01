"""The baseline's neutral CLAUDE.md is public-domain prose cut to what the Loom arms add to
a session's first request, measured against a loopback stand-in for the provider: no
credential in the container, one saved main request, an unchanged spending journal."""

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
        text = "# Title\n\nOne two three. Four, e.g. five, six. Seven?\n\n# Next\n\nEight nine."
        ends = neutral_guidance.sentence_ends(text)
        self.assertEqual([text[:end][-5:] for end in ends], ["hree.", " six.", "even?", "nine."])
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
            (folder / "claude-code.txt").write_text("session output")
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


class Runner:
    """Runs no container: saves the request a session in `image` would send. The common
    image sends 10,000 characters, the Loom arms 14,000 and 16,000, and a baseline the
    common image's plus its neutral text and a CLAUDE.md wrapper."""

    def __init__(self, wrappers, journal):
        self.wrappers, self.journal, self.calls, self.texts = list(wrappers), journal, [], {}

    def build(self, text):
        image = f"sha256:base-{len(self.texts)}"
        self.texts[image] = text
        return image

    def run_measurement(self, image, variables, script, *, network, workdir, folder, timeout):
        self.calls.append({"image": image, "env": variables, "script": script, "network": network})
        if image == "sha256:comm":
            chars = 10000
        elif image == "sha256:loom":
            chars = 16000 if "LOOM_NAMESPACE" in variables else 14000
        else:
            chars = 10000 + len(self.texts[image]) + self.wrappers.pop(0)
        body = main_request(chars - len(INSTRUCTION), model=variables["ANTHROPIC_MODEL"])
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
                {"order": order, "task_id": "task", "arm": arm, "mode": "baseline"}
                if arm == "baseline"
                else {"order": order, "task_id": "task", "arm": arm, "mode": "natural"}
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

    def measurement(self, wrappers, journal=None):
        journal = [] if journal is None else journal
        runner = Runner(wrappers, journal)
        measured = HookMeasurement(
            self.plan,
            self.agent,
            Path(tempfile.mkdtemp(dir=self.root)),
            runner=runner,
            journal_length=lambda: len(journal),
        )
        return measured, runner

    def match(self, measured, runner):
        return measured.match(
            "task", {"common": "sha256:comm", "loom": "sha256:loom"}, runner.build
        )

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
        self.assertEqual(saved["paid_requests"], 0)
        self.assertNotIn("text", saved["source"])
        self.assertEqual(
            [call["image"] for call in runner.calls],
            ["sha256:comm", "sha256:loom", "sha256:loom", "sha256:base-0", "sha256:base-1"],
        )
        self.assertEqual(
            [call["network"] for call in runner.calls],
            ["none", "owned-network", "owned-network", "none", "none"],
        )

    def test_no_session_holds_a_credential_and_loom_arms_use_the_measurement_scope(self):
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

    def test_a_billed_request_or_an_attempt_namespace_refuses(self):
        journal = []
        measured, runner = self.measurement([100], journal)
        journal.append({"event": "reserved"})
        with self.assertRaisesRegex(PermissionError, "spending journal changed"):
            self.match(measured, runner)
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
        self.assertEqual(row["difference"], public["tasks"]["task"]["difference"])
        self.assertEqual(set(row), set(public["tasks"]["task"]))
